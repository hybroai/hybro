"""Orchestrator ingress adapter for the single execution path.

This module is the *only* orchestrator surface the product entry points
(``execution/facade.py`` and ``api_gateway/routes``) are allowed to import. It
owns the ingress concerns between ``ExecutionRequest`` and the orchestrator
runtime:

* **Run-creation** — ``process_room_user_message`` prepares a Run and drives
  the orchestrator ``RoomSessionHost`` prompt for every new user message.
* **Ingress routing** — HITL answers and cancellation
  are dispatched to the orchestrator runtime (the only runtime).

Building the orchestrator's ``RoomSessionHost`` inputs from the request and
the persisted user message also lives here, so ``execution/facade.py`` stays
orchestrator-import-free.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal, Protocol
from uuid import uuid4

from approval import (
    HITLConflictError,
    HITLDeliveryUncertainError,
    HITLRoomMismatchError,
)
from common.dto.execution import (
    CancellationAck,
    ExecutionRequest,
    HITLRequest,
    OwnerCancelCause,
    StepResult,
    StepResultError,
)
from common.dto.hitl import (
    A2AInteractionSpec,
    ClientAnswerItem,
    ClientQuestion,
    HITLAnswerKind,
    HITLConfirmationAnswer,
    HITLInteractionKind,
    HITLMultiChoiceAnswer,
    HITLPolicyDecision,
    HITLPolicyDecisionAnswer,
    HITLQuestionAnswer,
    HITLQuestionSpec,
    HITLSingleChoiceAnswer,
    HITLTextAnswer,
    PassOnStage,
    held_for_client,
)
from common.observability import events as E
from common.observability import log_id
from common.utils.context_utils import split_agent_mentions
from common.utils.logger import get_logger
from common.utils.time import ensure_utc
from context_memory.translators import normalize_room_memory
from execution.adapters.session_host import (
    CLIENT_QUESTION_SURFACE_EMITS,
    LIFECYCLE_SETTLEMENT_TIMEOUT_SECONDS,
)
from execution.orchestrator.a2a_runtime.hitl import (
    REPLIES_PER_CALL,
    REPLIES_PER_QUESTION,
    reply_text_digest,
)
from execution.orchestrator.a2a_runtime.hitl_prompt import (
    prompt_type_for_question,
    public_question_fields,
)
from execution.orchestrator.a2a_runtime.interaction_outcome import (
    emit_hitl_resolved_events,
    public_activity_message_id,
    public_agent_label,
)
from execution.orchestrator.a2a_runtime.ledger import TERMINAL_AGENT_CALL_STATES
from execution.orchestrator.a2a_runtime.resources import (
    _OWNED_ROOM_FILE_URL_PATTERN,
)
from execution.orchestrator.models import (
    AuthorizationBasis,
    CandidateScopeSnapshot,
    ModelMessage,
    ModelTextPart,
    PreparedResourceRef,
    RunResourceManifestSnapshot,
    StoredStepResult,
    TextPart,
    UserMessage,
)
from execution.orchestrator.persistence import TERMINAL_RUN_STATUSES
from execution.orchestrator.public_text import sanitize_public_text
from execution.orchestrator.run_state import (
    AGENT_QUESTION_REPEATED,
    SURFACE_AGENT_QUESTIONS_TOOL_NAME,
    client_question_action_observation,
    client_question_call_entries,
    client_question_call_entry,
    pass_on_in_round,
    pass_on_receipt,
    pass_on_rounds,
)
from execution.orchestrator.session import (
    DefaultRunFactory,
    RunFactory,
    SessionConflict,
    schedule_run_recovery,
)
from execution.orchestrator.transcript import resolved_user_answers
from models.response import OrchestrationResponse

logger = get_logger(__name__)

MODE_PROFILE_MAP = {
    "direct": "fast",
    "supervisor": "ultimate",
    "passthrough": "passthrough",
}

_PROFILE_PINNED_INITIAL_ROUTING = "explicit_agent_first"
_PROFILE_PINNED_FINALIZATION = "pass_through"
_MAX_ROOM_HISTORY_MESSAGES = 10
_MAX_ROOM_HISTORY_CHARS_PER_MESSAGE = 4_000
# Earlier attachments and Agent artifacts a follow-up Run may select by ref.
_MAX_EARLIER_RESOURCES = 20
_MAX_EARLIER_RESOURCE_TURNS = 50

RoomMemoryReader = Callable[[str], Awaitable[dict[str, Any] | None]]

# A recorded pass on is left to its own pass inside this window; a retry after
# it writes a recovery wake. Two settlement timeouts per awaited surface emit.
CLIENT_QUESTION_WAKE_GRACE_SECONDS = (
    2 * LIFECYCLE_SETTLEMENT_TIMEOUT_SECONDS * CLIENT_QUESTION_SURFACE_EMITS
)


async def request_run_cancellation(
    run_store: Any,
    run: Any,
    *,
    cause: str = "user_requested",
) -> Any:
    """Claim the Run cancellation winner through the shared durable CAS."""

    command_id = f"cancel:{run.run_id}:{cause}"
    current = run
    for _attempt in range(4):
        result = await run_store.request_cancellation(
            current.run_id,
            expected_state_version=current.state_version,
            command_id=command_id,
            cause=cause,
            requested_at=datetime.now(UTC),
        )
        if result.run is None:
            raise OrchestratorRoutingError("Run cancellation CAS failed")
        current = result.run
        if result.outcome in {"accepted", "replayed"}:
            return current
        if current.status not in {
            "queued",
            "running",
            "waiting_external",
            "awaiting_user",
        }:
            return current
    raise OrchestratorRoutingError("Run cancellation CAS did not converge")


class UnsupportedEnvelopeError(ValueError):
    """The request envelope asks for something the orchestrator cannot serve."""


class OrchestratorRoutingError(RuntimeError):
    """The routing seam is misconfigured or a required binding is missing."""


class OrchestratorHITLNotOwnedError(OrchestratorRoutingError):
    """The interaction is not owned by the orchestrator A2A ingress.

    Supervisor ``ask_user`` interactions materialize through the unified
    Execution HITL service and must fall back to its HITL manager instead
    of the orchestrator call-ledger ingress.
    """


@dataclass(frozen=True, slots=True)
class AttachmentEnvelope:
    file_id: str
    mime_type: str | None = None
    size_bytes: int = 0
    content_digest: str = ""


@dataclass(frozen=True, slots=True)
class RoomMessageEnvelope:
    message_text: str
    mode: str
    candidate_agent_ids: list[str]
    attachments: list[AttachmentEnvelope] | None = None
    # Extracted attachment text (PDF/text projections) rendered into the
    # kernel's user message so the LLM can carry attachment facts into agent
    # tasks instead of losing them during task decomposition.
    attachment_texts: list[str] = field(default_factory=list)
    requesting_subject_id: str | None = None
    # The canonical scope source the candidates were resolved from; it feeds
    # the Run's frozen AuthorizationBasis (membership vs all-active-agents).
    scope_source: str = "explicit_selection"
    group_id: str | None = None
    # Model-facing projection of ``message_text``. The stored message keeps the
    # editor's ``<@agent-id|AgentName>`` token so the UI can render a chip, but
    # that token carries an internal id and a syntax the model cannot interpret,
    # so it is removed here. ``message_text`` stays the durable record.
    model_text: str | None = None
    # Display names the user explicitly addressed, in the order they appeared.
    # Naming an Agent is a user instruction to use it, so it reaches the model
    # as a separate, platform-authored note rather than as prose.
    addressed_agents: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RoomContext:
    history: tuple[ModelMessage, ...] = ()
    earlier_refs: tuple[PreparedResourceRef, ...] = ()


class RoomEnvelopeSource(Protocol):
    async def load_envelope(
        self, request: ExecutionRequest, *, message_id: str
    ) -> RoomMessageEnvelope: ...


class RoomMessageEnvelopeResolver:
    """Resolve the orchestrator inputs for one persisted user message.

    The route-validated ``ExecutionRequest`` supplies the mode and candidate
    scope; the persisted message supplies the text and attachments.
    """

    def __init__(
        self,
        *,
        get_user_message: Callable[[str], Awaitable[Any | None]],
        list_room_agent_ids: Callable[[str], Awaitable[list[str]]],
        list_group_agent_ids: Callable[[str], Awaitable[list[str]]] | None = None,
        list_all_active_agent_ids: Callable[[str | None], Awaitable[list[str]]]
        | None = None,
        attachment_text_reader: (
            Callable[[AttachmentEnvelope], Awaitable[str | None]] | None
        ) = None,
    ) -> None:
        self._get_user_message = get_user_message
        self._list_room_agent_ids = list_room_agent_ids
        self._list_group_agent_ids = list_group_agent_ids
        self._list_all_active_agent_ids = list_all_active_agent_ids
        self._attachment_text_reader = attachment_text_reader

    async def load_envelope(
        self, request: ExecutionRequest, *, message_id: str
    ) -> RoomMessageEnvelope:
        message = await self._get_user_message(message_id)
        if message is None:
            raise UnsupportedEnvelopeError(
                f"orchestrator cannot resolve user message {message_id!r}"
            )
        content = getattr(message, "message_content", None)
        message_text = getattr(content, "message_text", None)
        if not isinstance(message_text, str) or not message_text.strip():
            raise UnsupportedEnvelopeError(
                "orchestrator requires a non-empty user message"
            )

        mode = request.mode
        scope = request.agent_scope.model_dump(mode="json")
        candidate_agent_ids = await self._resolve_candidate_agent_ids(
            request.conversation_id, scope, user_id=request.sender_id
        )
        scope_source = str(scope.get("source") or "explicit_selection")
        group_id = (
            scope.get("group_id") if isinstance(scope.get("group_id"), str) else None
        )

        attachments = _attachments_from_message(content)
        # A passthrough Run sends the step's prompt as written; its agent gets
        # each file itself, so no file's text is read into the prompt.
        attachment_texts = (
            []
            if mode == "passthrough"
            else await self._resolve_attachment_texts(attachments)
        )
        requesting_subject_id = request.sender_id
        model_text, mentions = split_agent_mentions(message_text)
        # Only a mention that survived scope resolution names an Agent this Run
        # can actually call; a mention outside the candidate scope is dropped
        # with the token but not reported as addressed.
        in_scope = {str(agent_id) for agent_id in candidate_agent_ids}
        addressed_agents = tuple(
            dict.fromkeys(
                name for agent_id, name in mentions if str(agent_id) in in_scope
            )
        )
        return RoomMessageEnvelope(
            message_text=message_text,
            mode=mode,
            candidate_agent_ids=candidate_agent_ids,
            attachments=attachments,
            attachment_texts=attachment_texts,
            requesting_subject_id=requesting_subject_id,
            scope_source=scope_source,
            group_id=group_id,
            model_text=model_text,
            addressed_agents=addressed_agents,
        )

    async def _resolve_attachment_texts(
        self, attachments: list[AttachmentEnvelope]
    ) -> list[str]:
        """Project attachment contents into the kernel's user message."""
        if self._attachment_text_reader is None:
            return []
        blocks: list[str] = []
        for attachment in attachments:
            text = await self._attachment_text_reader(attachment)
            if text:
                blocks.append(
                    f"[attachment {attachment.file_id}"
                    f" ({attachment.mime_type or 'unknown'})]:\n{text}"
                )
        return blocks

    async def _resolve_candidate_agent_ids(
        self, conversation_id: str | None, scope: Any, *, user_id: str | None = None
    ) -> list[str]:
        if not isinstance(scope, dict):
            raise UnsupportedEnvelopeError(
                "orchestrator envelope is missing agent_scope"
            )
        source = scope.get("source")
        if source == "mention":
            agent_ids = scope.get("agent_ids") or []
            return [str(agent_id) for agent_id in agent_ids if agent_id]
        if source == "room_default":
            if conversation_id is None:
                raise UnsupportedEnvelopeError(
                    "orchestrator room scope requires conversation_id"
                )
            return await self._list_room_agent_ids(conversation_id)
        if source == "all_agents":
            if self._list_all_active_agent_ids is None:
                raise UnsupportedEnvelopeError(
                    "orchestrator all_agents scope is not bound"
                )
            return await self._list_all_active_agent_ids(user_id)
        if source == "saved_group":
            if self._list_group_agent_ids is None:
                raise UnsupportedEnvelopeError(
                    "orchestrator saved_group scope is not bound"
                )
            group_id = scope.get("group_id")
            if not isinstance(group_id, str) or not group_id.strip():
                raise UnsupportedEnvelopeError(
                    "orchestrator saved_group scope requires group_id"
                )
            return await self._list_group_agent_ids(group_id)
        raise UnsupportedEnvelopeError(
            f"orchestrator cannot serve agent scope {source!r}"
        )


def _attachments_from_message(content: Any) -> list[AttachmentEnvelope]:
    raw_attachments = getattr(content, "attachments", None)
    if not isinstance(raw_attachments, list):
        return []
    attachments: list[AttachmentEnvelope] = []
    for item in raw_attachments:
        file_id = (
            item.get("file_id")
            if isinstance(item, dict)
            else getattr(item, "file_id", None)
        )
        if not isinstance(file_id, str) or not file_id.strip():
            continue
        attachments.append(
            AttachmentEnvelope(
                file_id=file_id,
                mime_type=(
                    item.get("mime_type")
                    if isinstance(item, dict)
                    else getattr(item, "mime_type", None)
                ),
                size_bytes=(
                    item.get("size_bytes", 0)
                    if isinstance(item, dict)
                    else getattr(item, "size_bytes", 0)
                )
                or 0,
                content_digest=(
                    item.get("sha256", "")
                    if isinstance(item, dict)
                    else getattr(item, "sha256", "")
                )
                or "",
            )
        )
    return attachments


_UNSUCCESSFUL_RESULT_STATUSES = frozenset({"failed", "rejected", "expired", "canceled"})
_HYBRO_CALL_FAILED_MESSAGE = "Hybro could not complete the call to the agent."
_FILE_NOT_ACCEPTED_MESSAGE = "The agent does not accept one of the step's files."
_SKILL_NOT_FOUND_MESSAGE = "The agent has no skill with this id."
_QUESTION_REPEATED_MESSAGE = (
    "The agent asked again a question it had already asked in this step, so "
    "the step cannot go on. Start a new step."
)


def step_result_from_stored(stored: StoredStepResult) -> StepResult:
    """What a settled passthrough step's Run returned, for a client.

    ``file_ids`` are the owned room files among the dispatch result's
    artifact refs, in order and without repeats (data artifacts are skipped).
    ``error`` keeps Hybro's code (``code``, with fixed text, never the stored
    message) apart from the agent's (``agent_code``, ``agent_message``, stored
    already cut and sanitized).
    """
    file_ids: list[str] = []
    for ref in stored.artifact_refs:
        match = _OWNED_ROOM_FILE_URL_PATTERN.match(ref)
        if match is not None and match.group(1) not in file_ids:
            file_ids.append(match.group(1))
    error: StepResultError | None = None
    if stored.terminal_reason == "passthrough_file_not_accepted":
        error = StepResultError(
            code="file_not_accepted", message=_FILE_NOT_ACCEPTED_MESSAGE
        )
    elif stored.terminal_reason == "passthrough_skill_not_found":
        error = StepResultError(
            code="skill_not_found", message=_SKILL_NOT_FOUND_MESSAGE
        )
    elif AGENT_QUESTION_REPEATED in (stored.terminal_reason, stored.error_code):
        # The kernel ends the Run with this reason (a re-ask after a reply);
        # a2a_runtime fails the call with this code (a superseded re-ask).
        error = StepResultError(
            code=AGENT_QUESTION_REPEATED, message=_QUESTION_REPEATED_MESSAGE
        )
    elif stored.result_status in _UNSUCCESSFUL_RESULT_STATUSES:
        error = StepResultError(
            code=stored.error_code or f"agent_{stored.result_status}",
            message=_HYBRO_CALL_FAILED_MESSAGE if stored.error_code else None,
            agent_code=stored.agent_error_code,
            agent_message=stored.agent_error_message,
        )
    return StepResult(run_id=stored.run_id, file_ids=file_ids, error=error)


def map_mode_to_profile(mode: str) -> str:
    profile_id = MODE_PROFILE_MAP.get(mode)
    if profile_id is None:
        raise UnsupportedEnvelopeError(f"unsupported execution mode {mode!r}")
    return profile_id


# Scope source → AuthorizationBasis.kind. Scopes outside this map fall back to
# explicit_selection (per-turn user selection; skips room-membership refresh).
# Roster-derived kinds (room_member / saved_group_member) still require
# membership at authorization refresh.
_SCOPE_AUTHORIZATION_KINDS = {
    "mention": "mention",
    "room_default": "room_member",
    "saved_group": "saved_group_member",
    "all_agents": "all_active_agents",
}


def _build_candidate_scope(
    *,
    conversation_id: str,
    agent_ids: list[str],
    scope_source: str = "explicit_selection",
    group_id: str | None = None,
    requesting_subject_id: str | None = None,
) -> CandidateScopeSnapshot:
    basis = AuthorizationBasis(
        kind=_SCOPE_AUTHORIZATION_KINDS.get(scope_source, "explicit_selection"),
        conversation_id=conversation_id,
        group_id=group_id,
        selected_by_user_id=requesting_subject_id or None,
    )
    return CandidateScopeSnapshot(
        snapshot_id=f"scope-{_sha256_hex(json.dumps([conversation_id, sorted(agent_ids), scope_source, group_id or '']))}",
        source=scope_source,
        conversation_id=conversation_id,
        group_id=group_id,
        agent_ids=list(dict.fromkeys(agent_ids)),
        authorization_basis=basis,
    )


def _run_user_message(message_id: str, envelope: RoomMessageEnvelope) -> UserMessage:
    """The user message a Run's first pass is prompted with."""
    return UserMessage(
        message_id=message_id,
        content=[
            *(
                [TextPart(text=_addressed_agents_note(envelope.addressed_agents))]
                if envelope.addressed_agents
                else []
            ),
            TextPart(
                text=(
                    envelope.model_text
                    if envelope.model_text is not None
                    else envelope.message_text
                )
            ),
            *[TextPart(text=block) for block in envelope.attachment_texts],
        ],
        created_at=datetime.now(UTC),
    )


def _addressed_agents_note(names: tuple[str, ...]) -> str:
    """Platform-authored line naming the Agents the user explicitly addressed.

    It is rendered as its own part so the model can tell it apart from the
    user's prose, and it is the only signal that an explicit mention happened —
    the stored ``<@agent-id|AgentName>`` token never reaches the model.
    """
    return f"[Explicitly addressed by the user: {', '.join(names)}]"


def _build_resource_manifest(
    *,
    source_message_id: str,
    user_text: str | None,
    attachments: list[AttachmentEnvelope] | None,
    earlier_refs: tuple[PreparedResourceRef, ...] = (),
) -> RunResourceManifestSnapshot:
    from execution.resource_catalog import (
        AttachmentResource,
        ResourceCatalogSource,
        assemble_resource_catalog,
    )

    entries = assemble_resource_catalog(
        ResourceCatalogSource(
            user_message_id=source_message_id,
            user_text=user_text,
            attachments=[
                AttachmentResource(
                    file_id=attachment.file_id,
                    mime_type=attachment.mime_type,
                    size_bytes=attachment.size_bytes,
                    content_digest=attachment.content_digest,
                )
                for attachment in (attachments or [])
            ],
        )
    )
    refs = [
        PreparedResourceRef(
            ref_id=entry.ref_id,
            kind=entry.kind,
            source_message_id=entry.source_message_id,
            mime_type=entry.mime_type,
            size_bytes=entry.size_bytes,
            content_digest=entry.content_digest,
        )
        for entry in entries
    ]
    current = {ref.ref_id for ref in refs}
    refs.extend(ref for ref in earlier_refs if ref.ref_id not in current)
    return RunResourceManifestSnapshot(
        manifest_id=f"manifest-{_sha256_hex(json.dumps([ref.model_dump(mode='json') for ref in refs]))}",
        refs=refs,
        content_digest=_sha256_hex(
            json.dumps([ref.model_dump(mode="json") for ref in refs])
        ),
    )


def _attach_turn_records(messages: list[ModelMessage], records: dict[int, str]) -> None:
    """Append each earlier turn's record after that turn's answer.

    Keyed by the user message index; attaching to the following assistant
    message keeps the history alternating.
    """
    for index, record in records.items():
        target = (
            index + 1
            if index + 1 < len(messages) and messages[index + 1].role == "assistant"
            else index
        )
        messages[target] = ModelMessage(
            role=messages[target].role,
            content=[*messages[target].content, ModelTextPart(text=record)],
        )


def _history_entries(
    state: Any, current_turn_id: str
) -> tuple[list[tuple[str | None, ModelMessage]], list[str]]:
    """Recent history as ``(user turn id or None, message)`` plus all user turns.

    The window keeps the most recent messages and starts with a user turn.
    """
    user_turn_ids: list[str] = []
    # (user turn id or None for an answer, message) in history order.
    entries: list[tuple[str | None, ModelMessage]] = []
    for turn in state.conversation_history:
        if turn.turn_id == current_turn_id:
            continue
        content = turn.content or turn.brief_summary
        if not isinstance(content, str) or not content.strip():
            continue
        content = content.strip()[:_MAX_ROOM_HISTORY_CHARS_PER_MESSAGE]
        if turn.role == "user":
            user_turn_ids.append(turn.turn_id)
            entries.append(
                (
                    turn.turn_id,
                    ModelMessage(role="user", content=[ModelTextPart(text=content)]),
                )
            )
        elif turn.role == "supervisor" or (
            turn.role == "agent" and turn.agent_id == "system:hybro"
        ):
            entries.append(
                (
                    None,
                    ModelMessage(
                        role="assistant", content=[ModelTextPart(text=content)]
                    ),
                )
            )
    entries = entries[-_MAX_ROOM_HISTORY_MESSAGES:]
    while entries and entries[0][1].role != "user":
        entries.pop(0)
    return entries, user_turn_ids


def _run_resources(run: Any) -> list[tuple[PreparedResourceRef, str]]:
    """A finished Run's attachments and Agent artifacts, with short labels."""
    manifest = run.resource_manifest
    if manifest is None:
        return []
    agent_names = {
        entry.definition.name: entry.agent_display_name or entry.definition.label
        for entry in (run.tool_catalog.entries if run.tool_catalog else [])
    }
    producers: dict[str, str] = {}
    for message in run.transcript:
        name = agent_names.get(getattr(message, "tool_name", ""))
        if name is None or getattr(message, "kind", None) != "tool_result":
            continue
        for ref_id in message.artifact_refs:
            producers.setdefault(ref_id, name)
    resources: list[tuple[PreparedResourceRef, str]] = []
    for ref in manifest.refs:
        mime = ref.mime_type or "unknown type"
        if ref.kind == "attachment":
            resources.append((ref, f"attachment the user uploaded ({mime})"))
        elif ref.kind == "artifact":
            producer = producers.get(ref.ref_id)
            label = f"Artifact ({mime})"
            resources.append(
                (ref, f"{label} produced by {producer}" if producer else label)
            )
    return resources


def _earlier_turn_record(
    answers: list[tuple[str, str]],
    resources: list[tuple[str, PreparedResourceRef, str]],
    *,
    header: str,
) -> str | None:
    """Platform note with a turn's user answers and still-selectable files."""
    if not answers and not resources:
        return None
    lines = [header]
    if answers:
        lines.append("The user gave these answers; treat them as user-supplied facts:")
        lines.extend(
            f"- Question: {question}\n  Answer: {answer}"
            for question, answer in answers
        )
    if resources:
        lines.append(
            "Files that Agents can still receive by reference "
            "(pass the id through attachment_refs or artifact_refs):"
        )
        lines.extend(
            f"- {ref.ref_id}: {label}" for _turn, ref, label in reversed(resources)
        )
    return "\n".join(lines)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _map_interaction_answers(
    spec: A2AInteractionSpec, answers: list[dict[str, str]]
) -> list[HITLQuestionAnswer]:
    questions = {question.question_id: question for question in spec.questions}
    mapped: list[HITLQuestionAnswer] = []
    for raw in answers:
        question_id = raw.get("request_id")
        user_input = raw.get("user_input")
        if question_id not in questions:
            raise HITLConflictError(
                "The input request changed before submission. Refresh and try again."
            )
        question = questions[question_id]
        mapped.append(
            HITLQuestionAnswer(
                question_id=question_id,
                answer=_answer_for_question(question, user_input or ""),
            )
        )
    required = {
        question.question_id for question in spec.questions if question.required
    }
    if not required.issubset(answer.question_id for answer in mapped):
        raise HITLConflictError(
            "The input request changed before submission. Refresh and try again."
        )
    return mapped


class _ClientAnswerInvalid(Exception):
    """A client body that does not fit the stored question; names the field."""

    def __init__(self, field: str) -> None:
        super().__init__(field)
        self.field = field


def _client_typed_answers(
    spec: A2AInteractionSpec,
    *,
    items: list[ClientAnswerItem] | None,
    answer: str | None,
) -> list[HITLQuestionAnswer]:
    """Typed answers built against the stored spec, before anything is sent."""
    try:
        if answer is not None:
            if answer not in {"approve", "refuse"} or any(
                question.answer_kind != HITLAnswerKind.POLICY_DECISION
                for question in spec.questions
            ):
                raise _ClientAnswerInvalid("answer")
            decision = (
                HITLPolicyDecision.APPROVE
                if answer == "approve"
                else HITLPolicyDecision.DENY
            )
            typed = [
                HITLQuestionAnswer(
                    question_id=question.question_id,
                    answer=HITLPolicyDecisionAnswer(decision=decision),
                )
                for question in spec.questions
            ]
        elif items is not None:
            by_id = {question.question_id: question for question in spec.questions}
            typed = []
            seen: set[str] = set()
            for raw in items:
                question_id = raw.item_id
                if (
                    not isinstance(question_id, str)
                    or not question_id
                    or question_id in seen
                    or question_id not in by_id
                ):
                    raise _ClientAnswerInvalid("items")
                seen.add(question_id)
                typed.append(
                    HITLQuestionAnswer(
                        question_id=question_id,
                        answer=_typed_item_answer(by_id[question_id], raw.value),
                    )
                )
            # An items body has no client-visible order. Sorting makes a retry
            # in another order match the stored record and digest.
            typed.sort(key=lambda answer: answer.question_id)
        else:
            raise _ClientAnswerInvalid("items")
        spec.validate_answers(typed)
    except _ClientAnswerInvalid:
        raise
    except ValueError as exc:
        # Pydantic's ValidationError is a ValueError: a shape or length error.
        raise _ClientAnswerInvalid("answer" if answer is not None else "items") from exc
    return typed


def _typed_item_answer(  # noqa: C901
    question: HITLQuestionSpec, value: Any
) -> Any:
    kind = question.answer_kind
    if kind == HITLAnswerKind.TEXT:
        if not isinstance(value, str):
            raise _ClientAnswerInvalid("items")
        return HITLTextAnswer(text=value)
    if kind == HITLAnswerKind.SINGLE_CHOICE:
        if not isinstance(value, dict) or len(value) != 1:
            raise _ClientAnswerInvalid("items")
        if "choice" in value:
            if not isinstance(value["choice"], str):
                raise _ClientAnswerInvalid("items")
            return HITLSingleChoiceAnswer(choice=value["choice"])
        if "other" in value:
            if not isinstance(value["other"], str):
                raise _ClientAnswerInvalid("items")
            return HITLSingleChoiceAnswer(other=value["other"])
        raise _ClientAnswerInvalid("items")
    if kind == HITLAnswerKind.MULTI_CHOICE:
        if not isinstance(value, dict) or not set(value) <= {"choices", "other"}:
            raise _ClientAnswerInvalid("items")
        choices = value.get("choices", [])
        other = value.get("other")
        if not isinstance(choices, list) or not all(
            isinstance(choice, str) for choice in choices
        ):
            raise _ClientAnswerInvalid("items")
        if other is not None and not isinstance(other, str):
            raise _ClientAnswerInvalid("items")
        return HITLMultiChoiceAnswer(choices=choices, other=other)
    if kind == HITLAnswerKind.CONFIRMATION:
        if type(value) is not bool:
            raise _ClientAnswerInvalid("items")
        return HITLConfirmationAnswer(confirmed=value)
    raise _ClientAnswerInvalid("items")


def _client_answer_matches(
    record: Any,
    answers: list[HITLQuestionAnswer],
    *,
    answered_by_client_id: str,
    answered_by_person: bool,
) -> bool:
    return (
        record.answered_by_client_id == answered_by_client_id
        and getattr(record, "answered_by_person", False) == answered_by_person
        and list(record.answers) == answers
        and record.answer_digest
        == _digest_json([answer.model_dump(mode="json") for answer in answers])
    )


def _run_holds_for_client(run: Any, spec: A2AInteractionSpec) -> bool:
    request = getattr(run, "request", None)
    kinds = getattr(request, "client_question_kinds", None) or ()
    return held_for_client(
        [question.interaction_kind.value for question in spec.questions], kinds
    )


def _digest_json(value: object) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _answer_for_question(question: HITLQuestionSpec, user_input: str) -> Any:
    """Typed answer for the UI's text: a listed choice, or Other when allowed."""

    kind = question.answer_kind
    if kind == HITLAnswerKind.TEXT:
        return HITLTextAnswer(text=user_input)
    choices = set(question.choices or ())
    if kind == HITLAnswerKind.SINGLE_CHOICE:
        value = user_input.strip()
        if value in choices or not question.allow_other:
            return HITLSingleChoiceAnswer(choice=value)
        return HITLSingleChoiceAnswer(other=value)
    if kind == HITLAnswerKind.MULTI_CHOICE:
        tokens = [token.strip() for token in user_input.split(",") if token.strip()]
        if not question.allow_other:
            return HITLMultiChoiceAnswer(choices=tokens)
        other = ", ".join(token for token in tokens if token not in choices)
        return HITLMultiChoiceAnswer(
            choices=[token for token in tokens if token in choices],
            other=other or None,
        )
    normalized = user_input.strip().lower()
    if kind == HITLAnswerKind.CONFIRMATION:
        return HITLConfirmationAnswer(
            confirmed=normalized
            in {"true", "yes", "1", "confirm", "confirmed", "approve"}
        )
    if kind == HITLAnswerKind.POLICY_DECISION:
        # The UI offers Approve and Reject for policy decisions.
        if normalized in {"approve", "approved"}:
            return HITLPolicyDecisionAnswer(decision=HITLPolicyDecision.APPROVE)
        if normalized in {"reject", "rejected", "deny", "denied"}:
            return HITLPolicyDecisionAnswer(decision=HITLPolicyDecision.DENY)
        raise HITLConflictError("Answer this request with Approve or Reject.")
    raise UnsupportedEnvelopeError(
        f"orchestrator cannot serve HITL answer kind {kind.value!r} from legacy text"
    )


def _sanitized_question(
    row: ClientQuestion, secrets: tuple[str, ...]
) -> ClientQuestion:
    """The client reads the question in full, with secrets redacted."""
    if not secrets:
        return row
    items = [
        item.model_copy(
            update={
                "text": sanitize_public_text(item.text, secret_values=secrets),
                "label": (
                    sanitize_public_text(item.label, secret_values=secrets)
                    if item.label is not None
                    else None
                ),
                "choices": (
                    [
                        sanitize_public_text(choice, secret_values=secrets)
                        for choice in item.choices
                    ]
                    if item.choices is not None
                    else None
                ),
                "choice_options": (
                    [
                        option.model_copy(
                            update={
                                "value": sanitize_public_text(
                                    option.value, secret_values=secrets
                                ),
                                "label": (
                                    sanitize_public_text(
                                        option.label, secret_values=secrets
                                    )
                                    if option.label is not None
                                    else None
                                ),
                                "description": (
                                    sanitize_public_text(
                                        option.description, secret_values=secrets
                                    )
                                    if option.description is not None
                                    else None
                                ),
                            }
                        )
                        for option in item.choice_options
                    ]
                    if item.choice_options is not None
                    else None
                ),
            }
        )
        for item in row.items
    ]
    return row.model_copy(update={"items": items})


def _pass_on_recorded(run: Any, interaction_id: str, revision: int) -> bool:
    """A pass on of this question with its receipt (rule 2 of R16, R18)."""
    return pass_on_receipt(run, interaction_id, revision) == "recorded"


def _stage(
    interaction_id: str, round_: int, stage: Literal["passing_on", "canceled"]
) -> PassOnStage:
    return PassOnStage(interaction_id=interaction_id, round=round_, stage=stage)


def _publication_refused(run: Any, interaction_id: str) -> bool:
    return any(
        entry.tool_name == "surface_agent_questions"
        and entry.interaction_id == interaction_id
        and entry.state == "terminal"
        and entry.buffered_terminal_result is not None
        and entry.buffered_terminal_result.error_code == "surface_publication_failed"
        for batch in run.tool_batches
        for entry in batch.entries
    )


def _past_wake_grace(run: Any) -> bool:
    updated_at = getattr(run, "updated_at", None)
    if updated_at is None:
        return False
    now = datetime.now(UTC)
    return now - ensure_utc(updated_at) >= timedelta(
        seconds=CLIENT_QUESTION_WAKE_GRACE_SECONDS
    )


def _held_entry(run: Any, interaction_id: str) -> Any | None:
    """The call entry waiting on the question; never a surface entry."""
    for entry in client_question_call_entries(run):
        if (
            entry.held_interaction_id == interaction_id
            or entry.interaction_id == interaction_id
        ) and entry.state in {"input_required", "auth_required"}:
            return entry
    return None


def _publication_visible(run: Any, published: bool, interaction_id: str) -> bool:
    """Whether the owner may act on an interaction of this Run.

    A Run with held kinds keeps its questions out of the owner's Inbox until
    a pass on publishes them. The flag alone is set before the events and the
    surface entry's checkpoint, so the entry must also have left ``pending``.
    """
    request = getattr(run, "request", None)
    if request is None or not getattr(request, "client_question_kinds", None):
        return True
    if not published:
        return False
    return not any(
        entry.interaction_id == interaction_id
        and (
            entry.state == "pending"
            or (
                entry.tool_name == "surface_agent_questions"
                and entry.state == "terminal"
                and getattr(entry, "opaque_public_call_id", None) is None
            )
        )
        for batch in run.tool_batches
        for entry in batch.entries
    )


class _PreparedRunFactory:
    """Run factory that pins the Run id the catalog was prepared against."""

    def __init__(self, run_id: str, base: RunFactory) -> None:
        self._run_id = run_id
        self._base = base

    def create_run(
        self,
        *,
        config: Any,
        message: UserMessage,
        client_request_id: str | None,
    ) -> Any:
        run = self._base.create_run(
            config=config, message=message, client_request_id=client_request_id
        )
        return run.model_copy(update={"run_id": self._run_id})


class DualRuntimeRouter:
    """Thin orchestrator ingress adapter for the single execution path.

    Construction is cheap and non-IO. ``runtime`` is the composed orchestrator
    runtime; every ingress (message, cancellation, HITL answer) is served by
    the orchestrator directly.
    """

    def __init__(
        self,
        *,
        runtime: Any | None = None,
        envelope_source: RoomEnvelopeSource | None = None,
        run_factory: RunFactory | None = None,
        room_memory_reader: RoomMemoryReader | None = None,
    ) -> None:
        self._runtime = runtime
        self._envelope_source = envelope_source
        self._run_factory = run_factory or DefaultRunFactory()
        self._room_memory_reader = room_memory_reader

    # -- Ingress routing -------------------------------------------------

    async def route_cancellation_by_user_message(
        self,
        user_message_id: str,
        *,
        reason: str,
        cause: OwnerCancelCause = "user_requested",
        deletion_id: str | None = None,
        post_claim_cleanup: Callable[[], Awaitable[object]] | None = None,
    ) -> CancellationAck:
        """Claim durable Run cancellation before interrupting descendants."""
        if self._runtime is None:
            raise OrchestratorRoutingError("orchestrator cancellation is not bound")
        run = await self._runtime.run_store.load_by_user_message_id(user_message_id)
        if run is None:
            raise KeyError(user_message_id)
        run = await self._request_run_cancellation(run, cause=cause)
        command_id = f"cancel:{run.run_id}:{cause}"
        if run.status == "canceled" and run.cancellation_command_id == command_id:
            return CancellationAck(
                status="canceled", cancellation_applied=True, reconciled=True
            )
        if run.status != "canceling" or run.cancellation_command_id != command_id:
            return CancellationAck(
                status=run.status,
                cancellation_applied=False,
                reconciled=run.status != "canceling",
            )
        try:
            results = await self._runtime.cancellation_coordinator.cancel_run(
                run.run_id,
                reason=reason,
                deletion_id=deletion_id,
                notify_remote=True,
            )
            if any(
                state not in TERMINAL_AGENT_CALL_STATES for state in results.values()
            ):
                return self._pending_cancellation_ack()
            await self._cancel_owned_hitl_for_run(run, reason=reason)
            if post_claim_cleanup is not None:
                await post_claim_cleanup()
            settled = await self._runtime.session_host.reconcile_cancellation(run)
        except Exception as exc:
            logger.emit(
                E.RUN_CANCELLATION_RECONCILIATION_DEFERRED,
                exc=exc,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
                client_request_id=run.client_request_id,
            )
            return self._pending_cancellation_ack()
        if settled.run.status != "canceled":
            return self._pending_cancellation_ack()
        try:
            await self._runtime.session_host.signal_run_cancellation(run, command_id)
        except Exception as exc:
            logger.emit(
                E.RUN_CANCELLATION_CLEANUP_FAILED,
                exc=exc,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
                client_request_id=run.client_request_id,
            )
        return CancellationAck(
            status="canceled", cancellation_applied=True, reconciled=True
        )

    async def has_run_for_user_message(self, user_message_id: str) -> bool:
        if self._runtime is None:
            raise OrchestratorRoutingError("orchestrator run store is not bound")
        run = await self._runtime.run_store.load_by_user_message_id(user_message_id)
        return run is not None

    async def _request_run_cancellation(
        self, run: Any, *, cause: OwnerCancelCause = "user_requested"
    ) -> Any:
        return await request_run_cancellation(self._runtime.run_store, run, cause=cause)

    @staticmethod
    def _pending_cancellation_ack() -> CancellationAck:
        return CancellationAck(
            status="cancellation_pending",
            cancellation_applied=True,
            reconciled=False,
        )

    async def route_hitl_answer(
        self,
        *,
        interaction_id: str,
        answers: list[dict[str, str]],
        responder_id: str,
        conversation_id: str,
        answered_by_client_id: str | None = None,
        answered_by_person: bool = False,
    ) -> str:
        if self._runtime is None:
            raise OrchestratorRoutingError("orchestrator HITL ingress is not bound")
        read = await self._runtime.hitl_port.read_interaction(interaction_id)
        if read is None:
            raise OrchestratorHITLNotOwnedError(interaction_id)
        spec, route, _fingerprint = read
        if route.conversation_id != conversation_id:
            raise HITLRoomMismatchError("Room mismatch")
        run = await self._runtime.run_store.load(route.orchestration_run_id)
        await self._refuse_unpublished(run, interaction_id)
        mapped = _map_interaction_answers(spec, answers)
        return await self._resume_hitl_answer(
            interaction_id=interaction_id,
            answers=mapped,
            responder_id=responder_id,
            route=route,
            run=run,
            answered_by_client_id=answered_by_client_id,
            answered_by_person=answered_by_person,
        )

    async def _resume_hitl_answer(
        self,
        *,
        interaction_id: str,
        answers: list[HITLQuestionAnswer],
        responder_id: str,
        route: Any,
        run: Any,
        answered_by_client_id: str | None,
        answered_by_person: bool = False,
    ) -> str:
        """The shared tail of owner and client answers.

        Refuses an ended Run for a client, resumes the continuation, wakes the
        parked Run so the Agent's result reaches the Step in this request, and
        reclassifies an uncertain receipt from the ledger.
        """
        assert self._runtime is not None
        if run is None or run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            if answered_by_client_id is not None:
                # The answer is not recorded; a client is told so. An owner's
                # answer in the Panel is not refused this way.
                raise HITLConflictError("The question is no longer pending")
            return "canceled"
        try:
            state = await self._runtime.continuation.resume(
                call_record_id=route.call_record_id,
                interaction_id=interaction_id,
                interaction_revision=route.interaction_revision,
                route_fingerprint=route.fingerprint,
                answers=answers,
                authenticated_answerer_id=responder_id,
                answered_by_client_id=answered_by_client_id,
                answered_by_person=answered_by_person,
            )
        except (PermissionError, ValueError) as exc:
            # Durable answer identity/inventory/owner conflicts are stale
            # client state, not internal server failures.
            raise HITLConflictError(
                "HITL interaction changed before the answer was applied"
            ) from exc
        # The continuation coordinator durably publishes hitl_response and
        # run_resumed before dispatch, so an immediate follow-up challenge
        # cannot overtake the interaction it replaces. Then process the new
        # observation so the parked Run can leave suspension.
        await self._wake_after_hitl_resume(
            route.call_record_id,
            answered_interaction_id=interaction_id,
        )
        await self._follow_up_acknowledged_answer(
            route.call_record_id, answered_interaction_id=interaction_id
        )
        if state == "delivery_uncertain":
            # A continuation that returns terminal artifacts is routed through
            # the observation inbox before it can be applied to the call. The
            # synchronous wake above may prove that exact answered call
            # terminal even though the transport receipt was initially
            # classified as uncertain. Prefer that durable proof over a stale
            # 503; only an actually nonterminal call remains uncertain.
            latest = await self._runtime.call_ledger.load_by_record_id(
                route.call_record_id
            )
            marker = getattr(latest, "answer_applied", None)
            if (
                latest is not None
                and latest.state in TERMINAL_AGENT_CALL_STATES
                and marker is not None
                and marker.interaction_id == interaction_id
                and marker.interaction_revision == route.interaction_revision
            ):
                return latest.state
            # A different parked round (a new interaction or revision) can only
            # follow the Agent receiving this answer: delivery is proven.
            if (
                latest is not None
                and latest.state in {"input_required", "auth_required"}
                and (
                    latest.pending_interaction_id != interaction_id
                    or latest.interaction_revision != route.interaction_revision
                )
            ):
                return latest.state
            raise HITLDeliveryUncertainError(
                "HITL answer was recorded but continuation delivery is uncertain"
            )
        return state

    async def cancel_hitl_interaction(
        self,
        *,
        conversation_id: str,
        interaction_id: str,
        expected_version: int,
        cause: OwnerCancelCause = "user_requested",
    ) -> int:
        if self._runtime is None:
            raise OrchestratorRoutingError("orchestrator HITL ingress is not bound")
        read = await self._runtime.hitl_port.read_interaction(interaction_id)
        if read is None:
            raise KeyError(interaction_id)
        spec, route, _fingerprint = read
        if route.conversation_id != conversation_id:
            raise HITLRoomMismatchError("Room mismatch")
        if route.interaction_revision != expected_version:
            raise HITLConflictError("HITL interaction changed before cancellation")
        run = await self._runtime.run_store.load(route.orchestration_run_id)
        if run is None:
            raise KeyError(route.orchestration_run_id)
        await self._refuse_unpublished(run, interaction_id)
        run = await self._request_run_cancellation(run, cause=cause)
        command_id = f"cancel:{run.run_id}:{cause}"
        if run.status == "canceled" and run.cancellation_command_id == command_id:
            return expected_version
        if run.status != "canceling" or run.cancellation_command_id != command_id:
            raise HITLConflictError(
                f"Run cancellation lost to durable state {run.status}"
            )
        results = await self._runtime.cancellation_coordinator.cancel_run(
            route.orchestration_run_id,
            reason="hitl_canceled",
            notify_remote=True,
        )
        if any(state not in TERMINAL_AGENT_CALL_STATES for state in results.values()):
            raise OrchestratorRoutingError(
                "local Agent-call cancellation remains pending"
            )
        abandoned = await self._runtime.hitl_port.abandon(
            interaction_id,
            call_record_id=route.call_record_id,
            reason="user_canceled",
        )
        if abandoned not in {"accepted", "replayed", "absent"}:
            raise HITLConflictError("HITL interaction could not be canceled")
        # Close the public interaction before settling the owning Run; a
        # terminal run_settled event is invalid while HITL remains active.
        await self._emit_hitl_resolved_events(
            conversation_id=conversation_id,
            spec=spec,
            route=route,
            status="canceled",
        )
        await self._settle_canceled_interaction_run(run, command_id)
        return expected_version

    async def _settle_canceled_interaction_run(self, run: Any, command_id: str) -> None:
        """Settle the canceling Run of a canceled interaction and signal it."""
        from execution.orchestrator.run_state import KernelCancellationPending

        assert self._runtime is not None
        try:
            await self._runtime.session_host.reconcile_cancellation(run)
        except KernelCancellationPending as exc:
            # Another writer changed the canceling Run under the kernel: a
            # recovery pass that claimed it, a Stop, or another terminalizer.
            # That writer settles and signals the Run; otherwise the Run's
            # cancellation recovery claim stays due and recovery does. The
            # interaction is already canceled, so the cancel still succeeds.
            logger.emit(
                E.RUN_CANCELLATION_RECONCILIATION_DEFERRED,
                exc=exc,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
                client_request_id=run.client_request_id,
            )
            return
        await self._runtime.session_host.signal_run_cancellation(run, command_id)

    async def _refuse_unpublished(self, run: Any, interaction_id: str) -> None:
        """409 an owner action on a question its client has not released."""
        assert self._runtime is not None
        if run is None:
            return
        request = getattr(run, "request", None)
        if request is None or not getattr(request, "client_question_kinds", None):
            return
        if not _publication_visible(
            run,
            await self._runtime.hitl_port.is_published(interaction_id),
            interaction_id,
        ):
            raise HITLConflictError("The question is not waiting for the owner yet")

    async def _cancel_owned_hitl_for_run(self, run: Any, *, reason: str) -> None:
        hitl_port = getattr(self._runtime, "hitl_port", None)
        if hitl_port is None:
            return
        interactions = await hitl_port.get_eligible_interactions(run.conversation_id)
        for spec, route, _fingerprint in interactions:
            if route.orchestration_run_id != run.run_id:
                continue
            abandoned = await hitl_port.abandon(
                spec.interaction_id,
                call_record_id=route.call_record_id,
                reason=reason,
            )
            if abandoned not in {"accepted", "replayed", "absent"}:
                raise HITLConflictError("HITL interaction could not be canceled")
            if not await self._was_published(run, hitl_port, spec.interaction_id):
                # Held for the client and never published: the open turn
                # holds no request for it, so a canonical response would
                # break the room's fold. Abandoning it is the whole cancel.
                continue
            await self._emit_hitl_resolved_events(
                conversation_id=run.conversation_id,
                spec=spec,
                route=route,
                status="canceled",
            )

    @staticmethod
    async def _was_published(run: Any, hitl_port: Any, interaction_id: str) -> bool:
        """Whether an interaction of this Run reached the owner.

        A Run without held kinds publishes every interaction it parks on.
        """
        request = getattr(run, "request", None)
        if request is None or not getattr(request, "client_question_kinds", None):
            return True
        return bool(await hitl_port.is_published(interaction_id))

    async def _follow_up_acknowledged_answer(
        self, call_record_id: str, *, answered_interaction_id: str
    ) -> None:
        """Probe soon after an Agent acknowledged the answer with ``working``.

        Otherwise only the recovery cycle polls the call, so a completion a
        second later waits for the next cycle.
        """
        assert self._runtime is not None
        # Read with getattr because tests build partial runtimes.
        follow_ups = getattr(self._runtime, "continuation_follow_ups", None)
        if follow_ups is None:
            return
        try:
            call = await self._runtime.call_ledger.load_by_record_id(call_record_id)
        except Exception as exc:
            # The answer is already delivered; the recovery cycle polls the
            # call as before.
            logger.emit(
                E.HITL_CONTINUATION_FOLLOW_UP_FAILED,
                exc=exc,
                call_record_id=log_id(call_record_id),
            )
            return
        if (
            call is not None
            and call.state == "working"
            and call.continuation_state == "accepted"
        ):
            follow_ups.start(
                call_record_id,
                answered_interaction_id=answered_interaction_id,
                wake=self._wake_after_hitl_resume,
            )

    async def _wake_after_hitl_resume(
        self,
        call_record_id: str,
        *,
        answered_interaction_id: str | None = None,
        skip_when_parked: bool = True,
    ) -> None:
        if self._runtime is None:
            return
        processor = getattr(self._runtime, "observation_processor", None)
        ledger = getattr(self._runtime, "call_ledger", None)
        if processor is None or ledger is None:
            return
        call = await ledger.load_by_record_id(call_record_id)
        if call is None:
            return
        # Skip only when still waiting on the exact challenge just answered.
        # A different pending interaction is a real continuation round and its
        # observation must be delivered back to the kernel for model-first
        # presentation rather than auto-published by the A2A runtime.
        # A reply's wake turns the skip off: the Agent's response to a reply
        # may park the call on a new question, or on the same one again.
        if (
            skip_when_parked
            and call.state in {"input_required", "auth_required"}
            and (
                answered_interaction_id is None
                or call.pending_interaction_id == answered_interaction_id
            )
        ):
            return

        candidate_ids: list[str] = []
        inbox = getattr(self._runtime, "observation_inbox", None)
        if inbox is not None:
            try:
                matching = await inbox.list_due_for_call(
                    call_record_id,
                    due_at=datetime.now(UTC),
                    limit=100,
                )
            except Exception as exc:
                matching = []
                logger.emit(
                    E.HITL_WAKE_OBSERVATION_READ_FAILED,
                    exc=exc,
                    call_record_id=call_record_id,
                )
            matching.sort(
                key=lambda record: (
                    record.observation.event_kind == "terminal",
                    record.observation.observed_at,
                ),
                reverse=True,
            )
            candidate_ids.extend(record.observation_id for record in matching)
        candidate_ids.extend(reversed(call.recent_observation_ids))

        for observation_id in dict.fromkeys(candidate_ids):
            try:
                await processor.process(observation_id)
            except Exception as exc:
                logger.emit(
                    E.HITL_WAKE_OBSERVATION_PROCESSING_FAILED,
                    exc=exc,
                    call_record_id=call_record_id,
                    observation_id=observation_id,
                )
                continue
            break

    async def _emit_hitl_resolved_events(
        self,
        *,
        conversation_id: str,
        spec: A2AInteractionSpec,
        route: Any,
        status: str,
    ) -> None:
        if self._runtime is None:
            return
        run = await self._runtime.run_store.load(route.orchestration_run_id)
        canonical = run is not None
        delivery = getattr(self._runtime, "hitl_delivery", None)
        if delivery is None:
            if canonical:
                raise OrchestratorRoutingError("canonical HITL delivery is not bound")
            return
        call = await self._runtime.call_ledger.load_by_record_id(route.call_record_id)
        if call is None:
            if canonical:
                raise OrchestratorRoutingError(
                    "canonical HITL call is unavailable for public closure"
                )
            return
        await emit_hitl_resolved_events(
            record=call,
            interaction=spec,
            interaction_id=spec.interaction_id,
            status=status,
            hitl_delivery=delivery,
            run_store=self._runtime.run_store,
            canonical_control=getattr(
                self._runtime.continuation,
                "canonical_hitl_control",
                None,
            ),
        )

    async def get_client_questions(
        self, conversation_id: str, run_ids: list[str]
    ) -> list[ClientQuestion]:
        """The interactions of these Runs a client may read.

        Only those whose call still waits on the interaction and which are
        either held for the client or published; answered ones are dropped.
        """
        if self._runtime is None or not run_ids:
            return []
        runs = {}
        for run_id in run_ids:
            run = await self._runtime.run_store.load(run_id)
            if run is not None:
                runs[run_id] = run
        rows = await self._runtime.hitl_port.list_by_run_ids(
            run_ids,
            {run_id: run.request.user_message_id for run_id, run in runs.items()},
        )
        questions: list[ClientQuestion] = []
        for row in rows:
            run = runs.get(row.run_id)
            if run is None or run.conversation_id != conversation_id:
                continue
            call = await self._runtime.call_ledger.load_by_record_id(row.call_record_id)
            if (
                call is None
                or call.state not in {"input_required", "auth_required"}
                or call.pending_interaction_id != row.interaction_id
                or call.interaction_revision != row.interaction_revision
            ):
                continue
            answer = await self._runtime.hitl_port.read_answer_record(
                row.interaction_id, row.interaction_revision
            )
            if answer is not None:
                continue
            entry = client_question_call_entry(run, call.call_record_id)
            if entry is not None and (
                entry.interaction_fingerprint != call.interaction_fingerprint
                or entry.client_question_round != len(call.client_replies)
            ):
                # The round gate: the Agent asked again after a reply and the
                # kernel has not taken the new round yet.
                continue
            held = any(
                entry.held_interaction_id == row.interaction_id
                for batch in run.tool_batches
                for entry in batch.entries
            )
            published = _publication_visible(run, row.published, row.interaction_id)
            questions.append(
                _sanitized_question(
                    row.model_copy(
                        update={
                            "run_client_question_kinds": list(
                                run.request.client_question_kinds
                            ),
                            "user_message_id": run.request.user_message_id,
                            "client_request_id": run.client_request_id,
                            "held": held,
                            "published": published,
                            "agent_label": public_agent_label(
                                call,
                                run,
                                secret_values=tuple(
                                    getattr(self._runtime, "public_secret_values", ())
                                    or ()
                                ),
                            ),
                            "round": len(call.client_replies),
                            **_reply_fields(call, row.interaction_id),
                        }
                    ),
                    tuple(getattr(self._runtime, "public_secret_values", ()) or ()),
                )
            )
        return questions

    async def forward_agent_question(  # noqa: C901
        self, conversation_id: str, interaction_id: str
    ) -> str:
        """Release a held question to the owner by delivering a pass on.

        Returns ``passed_on``, ``pending``, ``busy``, ``unavailable``,
        ``failed`` or ``not_pending``; the Session maps them to HTTP.
        """
        if self._runtime is None:
            return "not_pending"
        read = await self._runtime.hitl_port.read_interaction(interaction_id)
        if read is None:
            read = await self._runtime.hitl_port.read_stored_interaction(interaction_id)
        if read is None:
            return "not_pending"
        _spec, route, _fingerprint = read
        if route.conversation_id != conversation_id:
            return "not_pending"
        run = await self._runtime.run_store.load(route.orchestration_run_id)
        if run is None:
            return "not_pending"
        request = getattr(run, "request", None)
        if request is None or not getattr(request, "client_question_kinds", None):
            return "not_held"
        revision = route.interaction_revision
        # The pre-check runs before the busy check and delivery, from the Run
        # and the stored published flag.
        receipt = pass_on_receipt(run, interaction_id, revision)
        if receipt == "superseded":
            # A pass on of a round that is over: the question was asked again
            # after a client reply and is held for the client again.
            return "not_pending"
        if receipt == "recorded" or _publication_refused(run, interaction_id):
            return await self._client_action_outcome(run, interaction_id, revision)
        if run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            return "not_pending"
        if getattr(run.recovery_claim, "owner_id", None) is not None:
            return "busy"
        if (
            run.status == "running"
            and getattr(run.recovery_claim, "owner_id", None) is None
            and _past_wake_grace(run)
        ):
            # A lease-less pass stopped after its ``held`` record and before
            # its hold checkpoint.
            await self._wake_recorded(
                run.run_id, interaction_id, revision, allow_unrecorded=True
            )
            return "busy"
        entry = _held_entry(run, interaction_id)
        if entry is None:
            return "not_pending"
        observation = client_question_action_observation(
            call_id=entry.call_id,
            interaction_id=interaction_id,
            interaction_revision=revision,
            observed_at=datetime.now(UTC),
            round=entry.client_question_round,
        )
        if observation.observation_id in entry.processed_observation_ids:
            return await self._client_action_outcome(run, interaction_id, revision)
        # The call's claim fences the pass on against a client's reply (4.4).
        claimed = await self._runtime.continuation.claim_parked(
            route.call_record_id, interaction_id
        )
        if claimed == "moved":
            # A reply is on its way to the Agent, or the Agent moved on.
            return "not_pending"
        if claimed == "busy":
            return "busy"
        try:
            outcome = await self._pass_on_claimed(
                conversation_id, interaction_id, revision, run.run_id, claimed
            )
        except asyncio.CancelledError:
            # The pass may not have checkpointed the pass on yet: the claim
            # is left to expire, so no reply commits before it does.
            raise
        except BaseException:
            await self._runtime.continuation.release_claim(claimed)
            raise
        await self._runtime.continuation.release_claim(claimed)
        return outcome

    async def _pass_on_claimed(  # noqa: C901
        self,
        conversation_id: str,
        interaction_id: str,
        revision: int,
        run_id: str,
        call: Any,
    ) -> str:
        """Deliver the pass on under the call's claim, past the round gate."""
        assert self._runtime is not None
        run = await self._runtime.run_store.load(run_id)
        if run is None or run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            return "not_pending"
        entry = client_question_call_entry(run, call.call_record_id)
        if entry is None or entry.state not in {"input_required", "auth_required"}:
            return "not_pending"
        if (
            entry.interaction_fingerprint != call.interaction_fingerprint
            or entry.client_question_round != len(call.client_replies)
        ):
            # The Agent asked again after a reply; the kernel has not taken
            # the new round yet.
            return "busy"
        # Built from the read under the claim, so it names the held round.
        observation = client_question_action_observation(
            call_id=entry.call_id,
            interaction_id=interaction_id,
            interaction_revision=revision,
            observed_at=datetime.now(UTC),
            round=entry.client_question_round,
        )
        if observation.observation_id in entry.processed_observation_ids:
            return await self._client_action_outcome(run, interaction_id, revision)

        from container import ClientQuestionActionBusy, deliver_client_question_action
        from execution.orchestrator.a2a_runtime.observations import SessionShuttingDown
        from execution.orchestrator.kernel import KernelConflict
        from execution.orchestrator.run_state import KernelCancellationPending

        try:
            await deliver_client_question_action(self._runtime, run, observation)
        except asyncio.CancelledError:
            # The request went away; the shielded pass, or shutdown's cancel,
            # left a recorded action. Wake recovery due now.
            await self._wake_recorded(
                run.run_id, interaction_id, revision, due_now=True
            )
            raise
        except KernelCancellationPending:
            return "not_pending"
        except SessionShuttingDown:
            await self._wake_recorded(
                run.run_id, interaction_id, revision, due_now=True
            )
            return "unavailable"
        except ClientQuestionActionBusy:
            return "busy"
        except (SessionConflict, KernelConflict):
            await self._wake_recorded(run.run_id, interaction_id, revision)
        except Exception as exc:
            await self._wake_recorded(
                run.run_id, interaction_id, revision, due_now=True
            )
            latest = await self._runtime.run_store.load(run.run_id)
            if latest is not None and _pass_on_recorded(
                latest, interaction_id, revision
            ):
                # The action is durable; recovery, or the next retry, carries
                # it. Answer from the pre-check instead of 502.
                logger.emit(
                    E.SESSION_QUESTION_PASS_ON_FAILED,
                    exc=exc,
                    run_id=log_id(run.run_id),
                    conversation_id=log_id(conversation_id),
                    interaction_id=log_id(interaction_id),
                )
                return await self._client_action_outcome(
                    latest, interaction_id, revision
                )
            # The ids only: an exception's text never reaches the log here.
            logger.emit(
                E.SESSION_QUESTION_PASS_ON_FAILED,
                exc=exc,
                run_id=log_id(run.run_id),
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )
            return "failed"
        # Every return, including a normal one, answers from the pre-check.
        latest = await self._runtime.run_store.load(run.run_id)
        if latest is None:
            return "not_pending"
        return await self._client_action_outcome(latest, interaction_id, revision)

    async def _client_action_outcome(
        self, run: Any, interaction_id: str, revision: int
    ) -> str:
        if _publication_refused(run, interaction_id):
            return "not_pending"
        recorded = _pass_on_recorded(run, interaction_id, revision)
        if not recorded:
            if run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
                return "not_pending"
            if (
                run.status == "running"
                and getattr(run.recovery_claim, "owner_id", None) is None
                and _past_wake_grace(run)
            ):
                await self._wake_recorded(
                    run.run_id, interaction_id, revision, allow_unrecorded=True
                )
            return "busy"
        assert self._runtime is not None
        published = await self._runtime.hitl_port.is_published(interaction_id)
        if _publication_visible(run, published, interaction_id):
            if run.status == "running" and _past_wake_grace(run):
                await self._wake_recorded(run.run_id, interaction_id, revision)
            return "passed_on"
        if run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            return "not_pending"
        if _past_wake_grace(run):
            await self._wake_recorded(run.run_id, interaction_id, revision)
        return "pending"

    async def _wake_recorded(
        self,
        run_id: str,
        interaction_id: str,
        revision: int,
        *,
        due_now: bool = False,
        allow_unrecorded: bool = False,
    ) -> None:
        """Schedule recovery for a pass on that has not published.

        A lease-less running Run may stop between the ``held`` record and its
        checkpoint, so its wake is written even before the pass is recorded.
        """
        if self._runtime is None:
            return
        conversation_id = None
        try:
            run = await self._runtime.run_store.load(run_id)
            if run is not None:
                conversation_id = run.conversation_id
            recorded = run is not None and _pass_on_recorded(
                run, interaction_id, revision
            )
            if (
                run is None
                or run.status in {"canceling", *TERMINAL_RUN_STATUSES}
                or (not due_now and not _past_wake_grace(run))
                or (
                    not recorded
                    and (
                        not allow_unrecorded
                        or run.status != "running"
                        or getattr(run.recovery_claim, "owner_id", None) is not None
                    )
                )
            ):
                return
            await schedule_run_recovery(
                self._runtime.run_store,
                run_id,
                next_attempt_at=datetime.now(UTC),
            )
        except Exception as exc:
            logger.emit(
                E.SESSION_QUESTION_PASS_ON_FAILED,
                exc=exc,
                run_id=log_id(run_id),
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )

    async def answer_client_question(  # noqa: C901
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
    ) -> str:
        """Answer one question of an opted-in Session as its client.

        Returns ``answered``, ``owner_only``, ``not_granted``,
        ``grant_unavailable``, ``not_pending``, ``not_found``, ``invalid_items``,
        ``invalid_answer``, ``busy``, ``pass_on_pending``,
        ``pass_on_unavailable``, ``pass_on_failed``, ``unconfirmed`` or
        ``failed``; the Session maps them to HTTP.
        """
        if self._runtime is None:
            return "not_found"
        read = await self._runtime.hitl_port.read_stored_interaction(interaction_id)
        if read is None:
            return "not_found"
        spec, route, _fingerprint = read
        if route.conversation_id != conversation_id:
            return "not_found"
        if any(
            question.interaction_kind == HITLInteractionKind.AUTH_CHALLENGE
            for question in spec.questions
        ):
            # D4: a client never answers a sign-in request; nothing is sent.
            return "owner_only"
        if any(
            question.interaction_kind == HITLInteractionKind.POLICY_DECISION
            for question in spec.questions
        ):
            if granted is None:
                return "grant_unavailable"
            if not granted:
                return "not_granted"
        try:
            answers = _client_typed_answers(spec, items=items, answer=answer)
        except _ClientAnswerInvalid as exc:
            return f"invalid_{exc.field}"
        existing = await self._runtime.hitl_port.read_answer_record(
            interaction_id, route.interaction_revision
        )
        if existing is not None:
            if not _client_answer_matches(
                existing,
                answers,
                answered_by_client_id=answered_by_client_id,
                answered_by_person=answered_by_person,
            ):
                return "not_pending"
            call = await self._runtime.call_ledger.load_by_record_id(
                route.call_record_id
            )
            if call is None:
                return "not_pending"
            marker = getattr(call, "answer_applied", None)
            if (
                call.state in TERMINAL_AGENT_CALL_STATES
                and marker is not None
                and marker.interaction_id == interaction_id
                and marker.interaction_revision == route.interaction_revision
            ):
                return "answered"
            pending_interaction_id = getattr(call, "pending_interaction_id", None)
            interaction_revision = getattr(call, "interaction_revision", None)
            moved_on = getattr(call, "state", None) in {
                "input_required",
                "auth_required",
            } and (
                (
                    pending_interaction_id is not None
                    and pending_interaction_id != interaction_id
                )
                or (
                    interaction_revision is not None
                    and interaction_revision != route.interaction_revision
                )
            )
            if moved_on:
                return "answered"
            if call.state in TERMINAL_AGENT_CALL_STATES:
                return "not_pending"
        run = await self._runtime.run_store.load(route.orchestration_run_id)
        if run is None or run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            return "not_pending"
        if existing is None and _run_holds_for_client(run, spec):
            published = await self._runtime.hitl_port.is_published(interaction_id)
            if not _publication_visible(run, published, interaction_id):
                outcome = await self.forward_agent_question(
                    conversation_id, interaction_id
                )
                if outcome != "passed_on":
                    return {
                        "busy": "busy",
                        "pending": "pass_on_pending",
                        "unavailable": "pass_on_unavailable",
                        "store_unavailable": "pass_on_unavailable",
                        "failed": "pass_on_failed",
                    }.get(outcome, "not_pending")
                latest = await self._runtime.run_store.load(route.orchestration_run_id)
                if latest is None or latest.status in {
                    "canceling",
                    *TERMINAL_RUN_STATUSES,
                }:
                    return "not_pending"
                run = latest
        read = await self._runtime.hitl_port.read_interaction(interaction_id)
        if read is None:
            return "not_pending"
        spec, route, _fingerprint = read
        if route.conversation_id != conversation_id:
            return "not_found"
        try:
            await self._refuse_unpublished(run, interaction_id)
        except HITLConflictError as exc:
            logger.emit(
                E.SESSION_CLIENT_ANSWER_FAILED,
                exc=exc,
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )
            return "not_pending"
        try:
            state = await self._resume_hitl_answer(
                interaction_id=interaction_id,
                answers=answers,
                responder_id=responder_id,
                route=route,
                run=run,
                answered_by_client_id=answered_by_client_id,
                answered_by_person=answered_by_person,
            )
        except HITLConflictError as exc:
            logger.emit(
                E.SESSION_CLIENT_ANSWER_FAILED,
                exc=exc,
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )
            return "not_pending"
        except HITLRoomMismatchError as exc:
            logger.emit(
                E.SESSION_CLIENT_ANSWER_FAILED,
                exc=exc,
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )
            return "not_found"
        except HITLDeliveryUncertainError as exc:
            logger.emit(
                E.SESSION_CLIENT_ANSWER_FAILED,
                exc=exc,
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )
            return "unconfirmed"
        except Exception as exc:
            logger.emit(
                E.SESSION_CLIENT_ANSWER_FAILED,
                exc=exc,
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )
            if is_retriable_pass_on_failure(exc):
                return "unconfirmed"
            return "failed"
        if state == "delivery_uncertain":
            return "unconfirmed"
        return "answered"

    async def reply_client_question(
        self,
        conversation_id: str,
        interaction_id: str,
        *,
        reply_id: str,
        text: str,
        granted: bool | None,
    ) -> str:
        """Commit a client's reply to a held question onto its Agent call.

        Returns ``replied``, ``conflict``, ``not_found``, ``not_held``,
        ``not_pending``, ``busy``, ``not_granted``, ``grant_unavailable``,
        ``limit`` or ``unavailable``; the Session maps them to HTTP.
        ``granted`` is the client's permission grant, ``None`` when it could
        not be read. ``replied`` means the reply is committed: a kick sends it
        now, and continuation recovery if the kick cannot.
        """
        if self._runtime is None:
            return "not_found"
        try:
            return await self._reply(
                conversation_id,
                interaction_id,
                reply_id=reply_id,
                text=text,
                granted=granted,
            )
        except Exception as exc:
            # The store is unreachable or shutting down; nothing was sent. A
            # retry with the same reply id is safe.
            logger.emit(
                E.SESSION_QUESTION_REPLY_FAILED,
                exc=exc,
                conversation_id=log_id(conversation_id),
                interaction_id=log_id(interaction_id),
            )
            return "unavailable"

    async def _reply(  # noqa: C901
        self,
        conversation_id: str,
        interaction_id: str,
        *,
        reply_id: str,
        text: str,
        granted: bool | None,
    ) -> str:
        assert self._runtime is not None
        read = await self._runtime.hitl_port.read_stored_interaction(interaction_id)
        if read is None:
            return "not_found"
        spec, route, _fingerprint = read
        if route.conversation_id != conversation_id:
            return "not_found"
        run = await self._runtime.run_store.load(route.orchestration_run_id)
        if run is None:
            return "not_found"
        if not run.request.client_question_kinds:
            return "not_held"
        call = await self._runtime.call_ledger.load_by_record_id(route.call_record_id)
        if call is None:
            return "not_pending"
        # Rule 3: a reply id already bound answers from its binding, even
        # after the Agent moved on.
        bound = next(
            (item for item in call.client_replies if item.reply_id == reply_id), None
        )
        if bound is not None:
            if (
                bound.interaction_id != interaction_id
                or bound.text_digest != reply_text_digest(text)
            ):
                return "conflict"
            return await self._replied(run, call, bound, spec)
        # Rule 4: held now, in the call's current round.
        if run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            return "not_pending"
        if not _parked_on_question(call, interaction_id):
            return "not_pending"
        entry = client_question_call_entry(run, call.call_record_id)
        if entry is not None and pass_on_in_round(
            entry, interaction_id, call.interaction_revision
        ):
            return "not_held"
        if run.status != "waiting_external":
            return "busy"
        if entry is None or entry.held_interaction_id != interaction_id:
            return "not_held"
        if entry.interaction_fingerprint != call.interaction_fingerprint or (
            entry.client_question_round != len(call.client_replies)
        ):
            return "busy"
        # Rule 5: permission and sign-in questions need the grant.
        if any(
            question.interaction_kind
            in {
                HITLInteractionKind.POLICY_DECISION,
                HITLInteractionKind.AUTH_CHALLENGE,
            }
            for question in spec.questions
        ):
            if granted is None:
                return "grant_unavailable"
            if not granted:
                return "not_granted"
        # Rule 6: the limits.
        same_question = sum(
            1
            for item in call.client_replies
            if item.interaction_id == interaction_id
            and item.interaction_fingerprint == call.interaction_fingerprint
        )
        if (
            same_question >= REPLIES_PER_QUESTION
            or len(call.client_replies) >= REPLIES_PER_CALL
        ):
            return "limit"
        # Rule 7: the commit, which checks rules 3, 4 and 6 again under the
        # call's claim.
        commit = await self._runtime.continuation.commit_reply(
            call_record_id=call.call_record_id,
            interaction_id=interaction_id,
            interaction_fingerprint=call.interaction_fingerprint,
            reply_id=reply_id,
            text=text,
            summary=_reply_summary(
                spec,
                text,
                tuple(getattr(self._runtime, "public_secret_values", ()) or ()),
            ),
            run_id=run.run_id,
        )
        if commit.outcome in {"committed", "replayed"}:
            assert commit.binding is not None
            if commit.outcome == "committed":
                logger.emit(
                    E.REPLY_COMMITTED,
                    conversation_id=log_id(conversation_id),
                    interaction_id=log_id(interaction_id),
                    reply_id=log_id(reply_id),
                    call_record_id=log_id(call.call_record_id),
                    run_id=log_id(run.run_id),
                )
            try:
                latest = await self._runtime.call_ledger.load_by_record_id(
                    call.call_record_id
                )
            except Exception as exc:
                logger.emit(
                    E.SESSION_QUESTION_REPLY_FAILED,
                    exc=exc,
                    conversation_id=log_id(conversation_id),
                    interaction_id=log_id(interaction_id),
                    run_id=log_id(run.run_id),
                )
                if commit.outcome == "committed":
                    # The commit left this reply's command pending: send it.
                    # A retry with the same reply id writes the record.
                    self._start_kick(call.call_record_id, commit.binding)
                return "unavailable"
            return await self._replied(run, latest, commit.binding, spec)
        return {
            "conflict": "conflict",
            "moved": "not_pending",
            "limit": "limit",
            "not_held": "not_held",
            "busy": "busy",
        }[commit.outcome]

    async def _replied(self, run: Any, call: Any, binding: Any, spec: Any) -> str:
        """Write the ``replied`` record, then kick a reply not yet sent.

        Both run on a first commit and on a retry, which repairs what a crash
        after the commit left: the record is idempotent, and the kick starts
        only while the call holds this reply's command, never sent. A kick on
        a send already uncertain would be one more inspection toward the
        call's limit, so recovery owns that call.
        """
        assert self._runtime is not None
        recorded = True
        try:
            await self._runtime.tool_runtime.record_client_question(
                conversation_id=run.conversation_id,
                run_id=run.run_id,
                client_request_id=run.client_request_id,
                interaction_id=binding.interaction_id,
                action="replied",
                request_ids=[question.question_id for question in spec.questions],
                round=binding.round,
                reply_summary=binding.summary,
            )
        except Exception as exc:
            recorded = False
            logger.emit(
                E.SESSION_QUESTION_REPLY_FAILED,
                exc=exc,
                conversation_id=log_id(run.conversation_id),
                interaction_id=log_id(binding.interaction_id),
                run_id=log_id(run.run_id),
            )
        command = getattr(call, "continuation_command", None)
        if (
            command is not None
            and command.command_id == binding.command_id
            and call.continuation_state == "pending"
        ):
            self._start_kick(call.call_record_id, binding)
        return "replied" if recorded else "unavailable"

    def _start_kick(self, call_record_id: str, binding: Any) -> None:
        kicks = getattr(self._runtime, "reply_kicks", None)
        if kicks is None:
            return
        kicks.start(
            call_record_id,
            command_id=binding.command_id,
            question_id=binding.interaction_id,
            wake=partial(self._wake_after_hitl_resume, skip_when_parked=False),
        )

    async def get_pass_on_stages(
        self,
        conversation_id: str,
        run_id: str,
        questions: list[tuple[str, int]],
    ) -> list[PassOnStage]:
        """Where each question's recorded pass on stands in its Run.

        ``questions`` are (interaction id, revision) pairs. The Run is loaded
        by id whatever its status. A question with no pass on recorded, or
        one that reached publication (the room log then has its records),
        gets no stage. A failed read, a missing Run or another room's Run
        raises: the room log named this Run.
        """
        if self._runtime is None or not questions:
            return []
        run = await self._runtime.run_store.load(run_id)
        if run is None or run.conversation_id != conversation_id:
            raise LookupError("run not found for the conversation")
        stages: list[PassOnStage] = []
        for interaction_id, revision in questions:
            stage = await self._pass_on_stage(run, interaction_id, revision)
            if stage is not None:
                stages.append(stage)
        return stages

    async def _pass_on_stage(
        self, run: Any, interaction_id: str, revision: int
    ) -> PassOnStage | None:
        """The stage of the newest pass on of one question; first match wins."""
        assert self._runtime is not None
        recorded = [
            (round_, entry)
            for entry in client_question_call_entries(run)
            for round_ in pass_on_rounds(entry, interaction_id, revision)
        ]
        if not recorded:
            return None
        round_, entry = max(recorded, key=lambda item: item[0])
        surfaces = [
            item
            for batch in run.tool_batches
            for item in batch.entries
            if item.tool_name == SURFACE_AGENT_QUESTIONS_TOOL_NAME
            and item.interaction_id == interaction_id
        ]
        reached: bool | None = None
        if run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
            reached = await self._reached_publication(surfaces, interaction_id)
            if not reached:
                # Never published: a canceling Run refuses the pass on, and
                # the cancel writes no response for an unpublished question.
                return _stage(interaction_id, round_, "canceled")
        newest = surfaces[-1] if surfaces else None
        if (
            newest is not None
            and newest.state == "terminal"
            and newest.buffered_terminal_result is not None
            and newest.buffered_terminal_result.error_code
            == "surface_publication_failed"
        ):
            return _stage(interaction_id, round_, "canceled")
        # A ToolResult ends the call entry but keeps its interaction id and
        # round, so rule 1 alone also holds for a call that is over.
        if (
            entry.state in {"input_required", "auth_required"}
            and pass_on_in_round(entry, interaction_id, revision)
        ) or any(item.state != "terminal" for item in surfaces):
            # The kernel writes ``passed_on`` and publishes.
            return _stage(interaction_id, round_, "passing_on")
        if reached is None:
            reached = await self._reached_publication(surfaces, interaction_id)
        if reached:
            return None
        # The call moved on before the kernel took the pass on: it is never
        # published, although its receipt still reads recorded.
        return _stage(interaction_id, round_, "canceled")

    async def _reached_publication(
        self, surfaces: list[Any], interaction_id: str
    ) -> bool:
        """The HITL store's published flag, or a surface entry made public."""
        assert self._runtime is not None
        if any(item.opaque_public_call_id is not None for item in surfaces):
            return True
        return bool(await self._runtime.hitl_port.is_published(interaction_id))

    async def get_run_questions(
        self, conversation_id: str, run_ids: list[str]
    ) -> list[ClientQuestion]:
        """Every interaction of these Runs, abandoned and answered included."""
        if self._runtime is None or not run_ids:
            return []
        runs = {}
        for run_id in run_ids:
            run = await self._runtime.run_store.load(run_id)
            if run is not None:
                runs[run_id] = run
        rows = await self._runtime.hitl_port.list_by_run_ids(
            run_ids,
            {run_id: run.request.user_message_id for run_id, run in runs.items()},
        )
        questions: list[ClientQuestion] = []
        for row in rows:
            run = runs.get(row.run_id)
            if run is None or run.conversation_id != conversation_id:
                continue
            call = await self._runtime.call_ledger.load_by_record_id(row.call_record_id)
            held = any(
                entry.held_interaction_id == row.interaction_id
                for batch in run.tool_batches
                for entry in batch.entries
            )
            questions.append(
                _sanitized_question(
                    row.model_copy(
                        update={
                            "run_client_question_kinds": list(
                                run.request.client_question_kinds
                            ),
                            "user_message_id": run.request.user_message_id,
                            "client_request_id": run.client_request_id,
                            "held": held,
                            "published": _publication_visible(
                                run, row.published, row.interaction_id
                            ),
                            "round": _latest_round(run, call, row.interaction_id),
                            **(
                                _reply_fields(call, row.interaction_id)
                                if call is not None
                                else {}
                            ),
                            "agent_label": (
                                public_agent_label(
                                    call,
                                    run,
                                    secret_values=tuple(
                                        getattr(
                                            self._runtime, "public_secret_values", ()
                                        )
                                        or ()
                                    ),
                                )
                                if call is not None
                                else None
                            ),
                        }
                    ),
                    tuple(getattr(self._runtime, "public_secret_values", ()) or ()),
                )
            )
        return questions

    async def get_pending_hitl(self, conversation_id: str) -> list[HITLRequest]:
        if self._runtime is None:
            return []

        interactions = await self._runtime.hitl_port.get_published_interactions(
            conversation_id
        )
        requests: list[HITLRequest] = []
        for spec, route, _fingerprint in interactions:
            run = await self._runtime.run_store.load(route.orchestration_run_id)
            if run is None:
                continue
            request = getattr(run, "request", None)
            if request is not None and getattr(request, "client_question_kinds", None):
                if not _publication_visible(
                    run,
                    await self._runtime.hitl_port.is_published(spec.interaction_id),
                    spec.interaction_id,
                ):
                    continue

            call = await self._runtime.call_ledger.load_by_record_id(
                route.call_record_id
            )
            if call is None:
                continue
            if call.state not in {"input_required", "auth_required"}:
                continue
            if call.pending_interaction_id != spec.interaction_id:
                continue

            user_message_id = run.request.user_message_id
            secret_values = tuple(
                getattr(self._runtime, "public_secret_values", ()) or ()
            )
            agent_name = public_agent_label(
                call,
                run,
                secret_values=secret_values,
            )
            for index, question in enumerate(spec.questions):
                choices = (
                    [
                        sanitize_public_text(
                            choice,
                            secret_values=secret_values,
                        )[:500]
                        for choice in list(question.choices)[:20]
                    ]
                    if question.choices is not None
                    else None
                )
                requests.append(
                    HITLRequest(
                        request_id=question.question_id,
                        conversation_id=conversation_id,
                        user_message_id=user_message_id,
                        source="agent",
                        prompt=sanitize_public_text(
                            question.prompt,
                            secret_values=secret_values,
                        )[:4000],
                        message_id=public_activity_message_id(call, run),
                        display_message_id=public_activity_message_id(call, run),
                        agent_name=agent_name,
                        orchestration_run_id=route.orchestration_run_id,
                        client_request_id=run.client_request_id,
                        prompt_type=prompt_type_for_question(question),
                        choices=choices,
                        **public_question_fields(question, secret_values=secret_values),
                        interaction_id=spec.interaction_id,
                        interaction_kind=question.interaction_kind.value,
                        interaction_status="pending",
                        interaction_version=route.interaction_revision,
                        question_count=len(spec.questions),
                        question_index=index,
                    )
                )
        return requests

    # -- Room message adapter ------------------------------------

    async def _resolve_envelope_and_profile(
        self, request: ExecutionRequest, *, message_id: str
    ) -> tuple[RoomMessageEnvelope, Any]:
        """Resolve and validate the envelope without any orchestrator side effect."""
        if self._runtime is None:
            raise OrchestratorRoutingError("orchestrator message adapter is not bound")
        if self._envelope_source is None:
            raise UnsupportedEnvelopeError(
                "orchestrator message adapter is not bound to a room envelope source"
            )
        envelope = await self._envelope_source.load_envelope(
            request, message_id=message_id
        )
        profile_id = map_mode_to_profile(envelope.mode)
        profile = self._runtime.profiles.get(profile_id)
        if profile is None:
            raise UnsupportedEnvelopeError(
                f"orchestrator profile {profile_id!r} is not resolved"
            )
        if (
            profile.initial_routing != _PROFILE_PINNED_INITIAL_ROUTING
            or profile.finalization != _PROFILE_PINNED_FINALIZATION
        ):
            raise UnsupportedEnvelopeError(
                "orchestrator cannot yet serve this profile's reserved "
                "routing/finalization dimensions"
            )
        return envelope, profile

    async def process_room_user_message(
        self,
        request: ExecutionRequest,
        *,
        message_id: str,
        before_run_start: Callable[[], bool],
    ) -> OrchestrationResponse:
        """Prepare and run the Room's next Run for one user message.

        ``before_run_start`` is asked right before the Run is created; False
        means the message was canceled first, so no Run starts.
        """
        envelope, profile = await self._resolve_envelope_and_profile(
            request, message_id=message_id
        )
        if request.time_limit_seconds is not None:
            # A session step may shorten its Run's limit, never lengthen it past
            # the owner's setting. Only a session send (passthrough) sets it.
            profile = profile.model_copy(
                update={
                    "deadline_seconds": min(
                        float(request.time_limit_seconds), profile.deadline_seconds
                    )
                }
            )
        conversation_id = request.conversation_id

        requesting_subject_id = envelope.requesting_subject_id or request.sender_id
        candidate_scope = _build_candidate_scope(
            conversation_id=conversation_id,
            agent_ids=envelope.candidate_agent_ids,
            scope_source=envelope.scope_source,
            group_id=envelope.group_id,
            requesting_subject_id=requesting_subject_id,
        )
        if not candidate_scope.agent_ids:
            # An empty scope cannot produce a meaningful kernel run; reject it
            # until the seam grows a zero-candidate synthesis path.
            raise UnsupportedEnvelopeError(
                "orchestrator candidate scope resolved to zero agents"
            )
        session_host = self._runtime.session_host
        # A passthrough Run (a Session step) gets a session of its own, keyed
        # by its Run id and dropped after its pass; it neither finds nor
        # replaces the Room's session.
        passthrough = profile.profile_id == "passthrough"
        if not passthrough:
            session = session_host.get_session(conversation_id)
            if session is not None:
                if await session.has_active_run():
                    raise SessionConflict("a Run is already active for this Room")
                # A session pins ONE Run id and ONE frozen catalog, so an idle
                # (terminal) session is replaced by a freshly prepared one for
                # every new message instead of replaying the stale Run id.
                session_host.drop_session(conversation_id)
        epoch = await self._runtime.epoch_store.read_active(conversation_id)
        if epoch is None:
            raise UnsupportedEnvelopeError("Room epoch is not active")
        # A passthrough Run sends the step's text to one skill and makes no
        # model turn, so it reads neither the Room's history nor its earlier
        # files.
        room_context = (
            RoomContext()
            if passthrough
            else await self._load_room_context(
                conversation_id,
                current_message_id=message_id,
                room_epoch=epoch.epoch,
            )
        )
        resource_manifest = _build_resource_manifest(
            source_message_id=message_id,
            user_text=envelope.message_text,
            attachments=envelope.attachments,
            earlier_refs=room_context.earlier_refs,
        )
        run_id = f"run-{uuid4().hex}"
        prepared = await self._runtime.catalog_assembler.prepare(
            run_id=run_id,
            conversation_id=conversation_id,
            room_epoch=epoch.epoch,
            requesting_subject_id=requesting_subject_id,
            candidate_scope=candidate_scope,
            resource_manifest=resource_manifest,
            authorization_basis_digest=_sha256_hex(
                json.dumps(
                    candidate_scope.authorization_basis.model_dump(mode="json"),
                    sort_keys=True,
                )
            ),
            created_at=datetime.now(UTC),
        )
        session_key = run_id if passthrough else conversation_id
        await session_host.create_session(
            conversation_id=conversation_id,
            profile=profile,
            candidate_scope=candidate_scope,
            requesting_subject_id=requesting_subject_id,
            frozen_catalog=prepared.snapshot,
            resource_manifest=resource_manifest,
            conversation_history=room_context.history,
            client_question_kinds=tuple(request.client_question_kinds),
            skill_id=request.skill_id,
            run_factory=_PreparedRunFactory(run_id, self._run_factory),
            session_key=run_id if passthrough else None,
        )

        try:
            started = before_run_start()
            message = _run_user_message(message_id, envelope) if started else None
        except BaseException:
            # The pass never started, so the host would never drop the session.
            session_host.drop_session(session_key)
            raise
        if message is None:
            session_host.drop_session(session_key)
            return OrchestrationResponse(
                conversation_id=conversation_id,
                success=False,
                error="Message was canceled before its Run started.",
                status_code=409,
            )
        # A passthrough Run's session is dropped by the host when its last
        # pass ends; a suspended Run resumes through the run-addressed sink,
        # as after a restart.
        result = await session_host.prompt(
            session_key,
            message,
            client_request_id=request.client_request_id,
        )
        return OrchestrationResponse(
            task_id=result.run.run_id if getattr(result, "run", None) else None,
            conversation_id=conversation_id,
            success=True,
            status_code=200,
        )

    async def _load_room_context(
        self,
        conversation_id: str,
        *,
        current_message_id: str,
        room_epoch: int | None = None,
    ) -> RoomContext:
        """Load earlier turns' history and the files they left for follow-ups.

        Room memory keeps only each turn's message and final answer. Each
        earlier turn's Run supplies what memory drops: answers the user gave
        during the turn, and the attachments and Agent artifacts it holds,
        which stay selectable by reference in the new Run (same Room epoch,
        most recent first, bounded).
        """
        if self._room_memory_reader is None:
            return RoomContext()
        document = await self._room_memory_reader(conversation_id)
        if not document:
            return RoomContext()
        entries, user_turn_ids = _history_entries(
            normalize_room_memory(document), f"message:{current_message_id}"
        )
        runs: dict[str, Any] = {}
        earlier = await self._earlier_resources(
            user_turn_ids, runs, room_epoch=room_epoch
        )
        kept = {turn_id for turn_id, _ in entries if turn_id is not None}
        messages = [message for _, message in entries]
        records: dict[int, str] = {}
        for index, (turn_id, _message) in enumerate(entries):
            if turn_id is None:
                continue
            run = await self._turn_run(turn_id, runs)
            record = _earlier_turn_record(
                resolved_user_answers(run.transcript) if run is not None else [],
                [item for item in earlier if item[0] == turn_id],
                header="[platform record of this earlier turn]",
            )
            if record:
                records[index] = record
        older = _earlier_turn_record(
            [],
            [item for item in earlier if item[0] not in kept],
            header="[platform record of older turns in this room]",
        )
        if older and messages:
            messages[0] = ModelMessage(
                role=messages[0].role,
                content=[*messages[0].content, ModelTextPart(text=older)],
            )
        _attach_turn_records(messages, records)
        return RoomContext(
            history=tuple(messages),
            earlier_refs=tuple(ref for _, ref, _label in reversed(earlier)),
        )

    async def _earlier_resources(
        self,
        user_turn_ids: list[str],
        runs: dict[str, Any],
        *,
        room_epoch: int | None,
    ) -> list[tuple[str, PreparedResourceRef, str]]:
        """Most recent earlier attachments and artifacts, newest first."""
        if room_epoch is None:
            return []
        found: list[tuple[str, PreparedResourceRef, str]] = []
        seen: set[str] = set()
        for turn_id in reversed(user_turn_ids[-_MAX_EARLIER_RESOURCE_TURNS:]):
            run = await self._turn_run(turn_id, runs)
            if run is None or run.request.room_epoch != room_epoch:
                continue
            for ref, label in reversed(_run_resources(run)):
                if ref.ref_id in seen:
                    continue
                seen.add(ref.ref_id)
                found.append((turn_id, ref, label))
                if len(found) >= _MAX_EARLIER_RESOURCES:
                    return found
        return found

    async def _turn_run(self, turn_id: str, runs: dict[str, Any]) -> Any | None:
        if turn_id in runs:
            return runs[turn_id]
        run_store = getattr(self._runtime, "run_store", None)
        run = None
        if run_store is not None and turn_id.startswith("message:"):
            try:
                run = await run_store.load_by_user_message_id(
                    turn_id.removeprefix("message:")
                )
            except Exception as exc:
                logger.emit(E.EARLIER_TURN_RUN_LOAD_FAILED, exc=exc, turn_id=turn_id)
        runs[turn_id] = run
        return run


def _reply_fields(call: Any, interaction_id: str) -> dict[str, Any]:
    """The summaries of the call's replies to this interaction, in order, and
    the round of the latest."""
    bindings = [
        binding
        for binding in call.client_replies
        if binding.interaction_id == interaction_id
    ]
    return {
        "reply_summaries": [binding.summary for binding in bindings],
        "reply_round": bindings[-1].round if bindings else None,
    }


def _latest_round(run: Any, call: Any, interaction_id: str) -> int:
    """The latest round recorded for this interaction: the call entry's while
    it is on the question, else that of its latest reply."""
    if call is None:
        return 0
    entry = client_question_call_entry(run, call.call_record_id)
    if entry is not None and entry.interaction_id == interaction_id:
        return entry.client_question_round
    rounds = [
        binding.round
        for binding in call.client_replies
        if binding.interaction_id == interaction_id
    ]
    return max(rounds, default=0)


_SIGN_IN_SUMMARY = "Replied to the sign-in request"
_REPLY_SUMMARY_CHARS = 500


def _reply_summary(
    spec: A2AInteractionSpec, text: str, secret_values: tuple[str, ...]
) -> str:
    """What the owner's view shows of a reply (4.8).

    A sign-in reply may carry a code or token the sanitizer does not know,
    so it is never stored.
    """
    if any(
        question.interaction_kind == HITLInteractionKind.AUTH_CHALLENGE
        for question in spec.questions
    ):
        return _SIGN_IN_SUMMARY
    return sanitize_public_text(text, secret_values=secret_values)[
        :_REPLY_SUMMARY_CHARS
    ]


def _parked_on_question(call: Any, interaction_id: str) -> bool:
    return (
        call.state in {"input_required", "auth_required"}
        and call.pending_interaction_id == interaction_id
        and call.continuation_command is None
    )


def is_retriable_pass_on_failure(exc: BaseException) -> bool:
    """Whether a retry can clear this failure: a transient store outage."""
    from pymongo.errors import PyMongoError

    from execution.orchestrator.a2a_runtime.errors import RecoverableAdapterError
    from execution.repository.orchestrator.stores import _is_transient_mongo_error

    if isinstance(exc, RecoverableAdapterError):
        return True
    return isinstance(exc, PyMongoError) and _is_transient_mongo_error(exc)


__all__ = [
    "AttachmentEnvelope",
    "DualRuntimeRouter",
    "MODE_PROFILE_MAP",
    "OrchestratorRoutingError",
    "RoomEnvelopeSource",
    "RoomMessageEnvelope",
    "RoomMessageEnvelopeResolver",
    "UnsupportedEnvelopeError",
    "is_retriable_pass_on_failure",
    "map_mode_to_profile",
]
