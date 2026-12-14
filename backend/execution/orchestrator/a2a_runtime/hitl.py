"""Typed invocation-owned HITL persistence and durable continuation commands."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal, Protocol

from common.dto.hitl import (
    A2AInteractionSpec,
    HITLAuthorizationResultAnswer,
    HITLQuestionAnswer,
)
from common.observability import events as E
from common.observability.logging import log_id
from common.utils.logger import get_logger
from common.utils.time import ensure_utc

from ..models import TextPart, ToolResult
from ..persistence import TERMINAL_RUN_STATUSES
from ..public_text import SecretValuesSource, bind_secret_values
from ..run_state import client_question_call_entry, pass_on_in_round
from .errors import (
    AgentCardContractError,
    AmbiguousRemoteEffectError,
    RecoverableAdapterError,
    RecoverableCheckpointError,
    RecoverableTransportError,
)
from .ingress import ObservationIngressError
from .interaction_outcome import (
    CanonicalHITLControlPublisher,
    acknowledge_reply,
    continuation_in_flight,
    emit_hitl_resolved_events,
    fail_repeated_question,
    park_call_for_interaction,
    repeats_superseded_question,
    unproven_re_ask,
)
from .ledger import (
    TERMINAL_AGENT_CALL_STATES,
    apply_observation,
    transition_call,
)
from .models import (
    A2AClientReplyBinding,
    A2AContinuationCommand,
    A2AObservationInboxRecord,
    A2ARuntimePolicy,
    AgentCallLedgerRecord,
    DurableHITLAnswerRecord,
    HITLAnswerAppliedMarker,
    NormalizedA2AObservation,
    VerifiedAuthReferenceBinding,
)
from .ports import (
    A2ADispatchPort,
    AgentCallLedgerStore,
    AgentToolBindingStore,
    AuthorizationRefreshPort,
    HITLApplicationPort,
    NormalizedObservationRecorder,
    ObservationInboxStore,
    RoomEpochStore,
)
from .terminal_interactions import TerminalInteractionFinalizer

logger = get_logger(__name__)

# Decision 17: two replies per question; R9: a storage bound per call.
REPLIES_PER_QUESTION = 2
REPLIES_PER_CALL = 100
# A lost claim on a parked call is retried this many times, this far apart.
PARKED_CLAIM_RETRIES = 3
PARKED_CLAIM_RETRY_SECONDS = 0.05

ReplyCommitOutcome = Literal[
    "committed", "replayed", "conflict", "moved", "limit", "not_held", "busy"
]


@dataclass(frozen=True)
class ReplyCommit:
    """The commit's outcome, with the binding when the reply is on the call."""

    outcome: ReplyCommitOutcome
    binding: A2AClientReplyBinding | None = None


class AuthReferenceVerificationPort(Protocol):
    async def verify(
        self,
        authorization_reference: str,
        *,
        authenticated_answerer_id: str,
        call_record_id: str,
        binding_id: str,
        binding_digest: str,
        conversation_id: str,
        room_epoch: int,
        interaction_id: str,
        interaction_revision: int,
        route_fingerprint: str,
        interaction_fingerprint: str,
        question_id: str,
        challenge_digest: str,
        answer_digest: str,
    ) -> str: ...


class A2AContinuationCoordinator:
    def __init__(
        self,
        *,
        ledger: AgentCallLedgerStore,
        bindings: AgentToolBindingStore,
        hitl: HITLApplicationPort,
        room_epochs: RoomEpochStore,
        authorization: AuthorizationRefreshPort,
        auth_references: AuthReferenceVerificationPort,
        dispatch: A2ADispatchPort,
        observations: NormalizedObservationRecorder,
        inbox: ObservationInboxStore,
        policy: A2ARuntimePolicy | None = None,
        worker_id: str = "a2a-continuation",
        hitl_delivery: Any | None = None,
        run_store: Any | None = None,
        canonical_hitl_control: CanonicalHITLControlPublisher | None = None,
        public_secret_values: SecretValuesSource = (),
    ) -> None:
        self.ledger = ledger
        self.bindings = bindings
        self.hitl = hitl
        self.terminal_interactions = TerminalInteractionFinalizer(hitl)
        self.room_epochs = room_epochs
        self.authorization = authorization
        self.auth_references = auth_references
        self.dispatch = dispatch
        self.observations = observations
        # Read only to find a refused continuation's failure row, which is
        # final: a call with one is never authorized and sent again.
        self.inbox = inbox
        self.policy = policy or A2ARuntimePolicy()
        self.worker_id = worker_id
        self.hitl_delivery = hitl_delivery
        self.run_store = run_store
        self.canonical_hitl_control = canonical_hitl_control
        self._public_secret_values = bind_secret_values(public_secret_values)

    @property
    def public_secret_values(self) -> tuple[str, ...]:
        return self._public_secret_values()

    @public_secret_values.setter
    def public_secret_values(self, value: SecretValuesSource) -> None:
        self._public_secret_values = bind_secret_values(value)

    async def resume(
        self,
        *,
        call_record_id: str,
        interaction_id: str,
        interaction_revision: int,
        route_fingerprint: str,
        answers: list[HITLQuestionAnswer],
        authenticated_answerer_id: str,
        answered_by_client_id: str | None = None,
        answered_by_person: bool = False,
    ) -> str:
        """Apply the answers as ``authenticated_answerer_id``, the owner.

        ``answered_by_client_id`` names a client with the owner's grant that
        gave them. It and ``answered_by_person`` are part of the answer's
        identity, so the same answer from another answerer or with another mark
        is refused rather than replayed.
        """
        try:
            return await self._resume(
                call_record_id=call_record_id,
                interaction_id=interaction_id,
                interaction_revision=interaction_revision,
                route_fingerprint=route_fingerprint,
                answers=answers,
                authenticated_answerer_id=authenticated_answerer_id,
                answered_by_client_id=answered_by_client_id,
                answered_by_person=answered_by_person,
            )
        except RecoverableAdapterError:
            return "delivery_uncertain"

    async def _resume(  # noqa: C901
        self,
        *,
        call_record_id: str,
        interaction_id: str,
        interaction_revision: int,
        route_fingerprint: str,
        answers: list[HITLQuestionAnswer],
        authenticated_answerer_id: str,
        answered_by_client_id: str | None,
        answered_by_person: bool,
    ) -> str:
        call = await self.ledger.load_by_record_id(call_record_id)
        if call is None:
            raise KeyError(call_record_id)
        if await self._run_blocks_continuation(call):
            if answered_by_client_id is not None:
                # Nothing is recorded; the router refuses the client's answer.
                raise PermissionError("Run ended before the answer was recorded")
            return "canceled"
        answer_digest = _digest_json(
            [answer.model_dump(mode="json") for answer in answers]
        )
        existing_answer = await self.hitl.read_answer_record(
            interaction_id, interaction_revision
        )
        if existing_answer is not None:
            await self._validate_existing_answer_retry(
                call,
                existing_answer,
                interaction_id=interaction_id,
                interaction_revision=interaction_revision,
                route_fingerprint=route_fingerprint,
                answer_digest=answer_digest,
                answers=answers,
                authenticated_answerer_id=authenticated_answerer_id,
                answered_by_client_id=answered_by_client_id,
                answered_by_person=answered_by_person,
            )
            if call.answer_applied is not None:
                self._validate_applied_outcome(call, existing_answer)
                if call.terminal_result is not None:
                    return await self._finalized_state(call)
                if call.continuation_command is not None:
                    if call.state in {"resuming", "delivery_uncertain", "working"}:
                        return await self.recover_call(call_record_id=call_record_id)
                    return await self._finalized_state(call)
        if call.terminal_result is not None:
            raise ValueError("terminal call has no matching applied HITL answer")
        if (
            call.state == "resuming"
            and call.continuation_command is not None
            and call.continuation_command.reply_id is None
        ):
            # A client reply's command is delivered by its kick and by
            # recovery, never by an answer request.
            return await self.recover_call(call_record_id=call_record_id)
        self._validate_waiting_call(
            call,
            interaction_id=interaction_id,
            interaction_revision=interaction_revision,
            authenticated_answerer_id=authenticated_answerer_id,
        )
        await self._validate_challenge_and_answers(
            call,
            interaction_id=interaction_id,
            interaction_revision=interaction_revision,
            route_fingerprint=route_fingerprint,
            answers=answers,
        )
        if existing_answer is not None:
            marked = await self._persist_answer_marker(call, existing_answer)
            if marked is None:
                return "delivery_uncertain"
            return await self._create_or_replay_command(marked, existing_answer)
        (
            verified_auth_digests,
            verified_auth_bindings,
        ) = await self._verify_auth_references(
            call,
            interaction_id=interaction_id,
            interaction_revision=interaction_revision,
            route_fingerprint=route_fingerprint,
            answer_digest=answer_digest,
            answers=answers,
            authenticated_answerer_id=authenticated_answerer_id,
        )
        await self.hitl.answer(
            interaction_id=interaction_id,
            interaction_revision=interaction_revision,
            route_fingerprint=route_fingerprint,
            answers=answers,
            authenticated_answerer_id=authenticated_answerer_id,
            verified_auth_reference_digests=verified_auth_digests,
            verified_auth_references=verified_auth_bindings,
            answered_by_client_id=answered_by_client_id,
            answered_by_person=answered_by_person,
        )
        answer_record = await self.hitl.read_answer_record(
            interaction_id, interaction_revision
        )
        if answer_record is None:
            raise RuntimeError("durable HITL answer record is missing")
        marked = await self._persist_answer_marker(call, answer_record)
        if marked is None:
            return "delivery_uncertain"
        return await self._create_or_replay_command(marked, answer_record)

    async def reconcile_answer(self, *, call_record_id: str) -> str:
        try:
            return await self._reconcile_answer(call_record_id=call_record_id)
        except RecoverableAdapterError as exc:
            logger.emit(
                E.HITL_ANSWER_RECONCILE_DEFERRED,
                exc=exc,
                call_record_id=call_record_id,
            )
            return "delivery_uncertain"

    async def _reconcile_answer(self, *, call_record_id: str) -> str:
        call = await self.ledger.load_by_record_id(call_record_id)
        if call is None:
            raise KeyError(call_record_id)
        if await self._run_blocks_continuation(call):
            return "canceled"
        if call.terminal_result is not None:
            return await self._finalized_state(call)
        if call.continuation_command is not None:
            return await self.recover_call(call_record_id=call_record_id)
        if (
            call.state not in {"input_required", "auth_required"}
            or call.pending_interaction_id is None
            or call.interaction_revision is None
        ):
            return call.state
        answer_record = await self.hitl.read_answer_record(
            call.pending_interaction_id, call.interaction_revision
        )
        # On a replied call, an answer older than the latest park belongs to
        # an earlier ask of this question; recovery never sends it again.
        if answer_record is None or _answer_predates_park(call, answer_record):
            return call.state
        if (
            _digest(answer_record.authenticated_answerer_id)
            != call.requesting_subject_digest
        ):
            raise PermissionError("durable answer owner does not match call")
        if await self.hitl.read_interaction(call.pending_interaction_id) is None:
            # An answered interaction becomes unreadable only when it is
            # closed (abandoned), which is permanent. Its public projection
            # can never be emitted, so retrying would never converge.
            return call.state
        marked = await self._persist_answer_marker(call, answer_record)
        if marked is None:
            current = await self.ledger.load_by_record_id(call_record_id)
            return current.state if current is not None else "delivery_uncertain"
        return await self._create_or_replay_command(marked, answer_record)

    async def recover_call(self, *, call_record_id: str) -> str:
        try:
            return await self._recover_call(call_record_id=call_record_id)
        except RecoverableAdapterError as exc:
            logger.emit(
                E.HITL_CONTINUATION_RECOVERY_DEFERRED,
                exc=exc,
                call_record_id=call_record_id,
            )
            return "delivery_uncertain"

    async def _recover_call(self, *, call_record_id: str) -> str:
        call = await self.ledger.load_by_record_id(call_record_id)
        if call is None:
            raise KeyError(call_record_id)
        if await self._run_blocks_continuation(call):
            return "canceled"
        if call.terminal_result is not None:
            return await self._finalized_state(call)
        if call.continuation_command is None:
            return await self.reconcile_answer(call_record_id=call_record_id)
        recoverable_states = {"resuming", "delivery_uncertain"}
        if call.state == "working" and call.continuation_state == "accepted":
            recoverable_states = recoverable_states | {"working"}
        if call.state not in recoverable_states:
            return call.state
        claimed = await self._claim(call)
        if claimed is None:
            return call.state
        inspect = claimed.continuation_state in {
            "dispatching",
            "delivery_uncertain",
            "accepted",
        }
        return await self._deliver(claimed, inspect=inspect)

    async def _validate_existing_answer_retry(
        self,
        call: AgentCallLedgerRecord,
        answer_record: DurableHITLAnswerRecord,
        *,
        interaction_id: str,
        interaction_revision: int,
        route_fingerprint: str,
        answer_digest: str,
        answers: list[HITLQuestionAnswer],
        authenticated_answerer_id: str,
        answered_by_client_id: str | None,
        answered_by_person: bool,
    ) -> None:
        if (
            answer_record.interaction_id != interaction_id
            or answer_record.interaction_revision != interaction_revision
            or answer_record.route_fingerprint != route_fingerprint
            or answer_record.authenticated_answerer_id != authenticated_answerer_id
            or answer_record.answered_by_client_id != answered_by_client_id
            or answer_record.answered_by_person != answered_by_person
            or answer_record.answer_digest != answer_digest
            or answer_record.answers != answers
            or _digest(authenticated_answerer_id) != call.requesting_subject_digest
        ):
            raise PermissionError("HITL answer retry changed challenge identity")
        if call.state not in TERMINAL_AGENT_CALL_STATES:
            await self._validate_challenge_and_answers(
                call,
                interaction_id=interaction_id,
                interaction_revision=interaction_revision,
                route_fingerprint=route_fingerprint,
                answers=answers,
            )

    def _validate_applied_outcome(
        self,
        call: AgentCallLedgerRecord,
        answer_record: DurableHITLAnswerRecord,
    ) -> None:
        marker = _answer_marker(answer_record)
        if call.answer_applied != marker:
            raise PermissionError("applied HITL marker changed")
        command = call.continuation_command
        if command is not None and (
            command.interaction_id != answer_record.interaction_id
            or command.interaction_revision != answer_record.interaction_revision
            or command.answer_digest != answer_record.answer_digest
            or command.answers != answer_record.answers
        ):
            raise PermissionError("applied HITL continuation identity changed")
        consumed = {
            binding.reference_digest: binding
            for binding in call.consumed_auth_references
        }
        if any(
            consumed.get(binding.reference_digest) != binding
            for binding in answer_record.verified_auth_references
        ):
            raise PermissionError("applied HITL proof identity changed")

    def _validate_waiting_call(
        self,
        call: AgentCallLedgerRecord,
        *,
        interaction_id: str,
        interaction_revision: int,
        authenticated_answerer_id: str,
    ) -> None:
        if (
            call.state not in {"input_required", "auth_required"}
            or call.pending_interaction_id != interaction_id
            or call.interaction_revision != interaction_revision
            or call.interaction_fingerprint is None
        ):
            raise ValueError("call is not waiting on this interaction")
        if _digest(authenticated_answerer_id) != call.requesting_subject_digest:
            raise PermissionError("authenticated answerer does not own this call")

    async def _validate_challenge_and_answers(
        self,
        call: AgentCallLedgerRecord,
        *,
        interaction_id: str,
        interaction_revision: int,
        route_fingerprint: str,
        answers: list[HITLQuestionAnswer],
    ) -> None:
        stored = await self.hitl.read_interaction(interaction_id)
        if stored is None:
            raise ValueError("HITL interaction is missing")
        spec, route, interaction_fingerprint = stored
        if (
            route.fingerprint != route_fingerprint
            or route.interaction_revision != interaction_revision
            or route.interaction_fingerprint != interaction_fingerprint
            or interaction_fingerprint != call.interaction_fingerprint
            or route.call_record_id != call.call_record_id
        ):
            raise ValueError("HITL challenge identity changed")
        spec.validate_answers(answers)

    async def _verify_auth_references(
        self,
        call: AgentCallLedgerRecord,
        *,
        interaction_id: str,
        interaction_revision: int,
        route_fingerprint: str,
        answer_digest: str,
        answers: list[HITLQuestionAnswer],
        authenticated_answerer_id: str,
    ) -> tuple[list[str], list[VerifiedAuthReferenceBinding]]:
        verified: list[str] = []
        bindings: list[VerifiedAuthReferenceBinding] = []
        if call.interaction_fingerprint is None:
            raise ValueError("call has no interaction fingerprint")
        for answer in answers:
            if not isinstance(answer.answer, HITLAuthorizationResultAnswer):
                continue
            reference = answer.answer.authorization_reference
            challenge_digest = _digest_json(
                {
                    "interaction_id": interaction_id,
                    "interaction_revision": interaction_revision,
                    "route_fingerprint": route_fingerprint,
                    "interaction_fingerprint": call.interaction_fingerprint,
                    "question_id": answer.question_id,
                }
            )
            issuer_proof = await self.auth_references.verify(
                reference,
                authenticated_answerer_id=authenticated_answerer_id,
                call_record_id=call.call_record_id,
                binding_id=call.binding_id,
                binding_digest=call.binding_digest,
                conversation_id=call.conversation_id,
                room_epoch=call.room_epoch,
                interaction_id=interaction_id,
                interaction_revision=interaction_revision,
                route_fingerprint=route_fingerprint,
                interaction_fingerprint=call.interaction_fingerprint,
                question_id=answer.question_id,
                challenge_digest=challenge_digest,
                answer_digest=answer_digest,
            )
            if not issuer_proof:
                raise PermissionError("authorization reference was not verified")
            binding = VerifiedAuthReferenceBinding(
                reference_digest=_digest(reference),
                proof_digest=_digest_json(
                    {
                        "issuer_proof": issuer_proof,
                        "challenge_digest": challenge_digest,
                        "answer_digest": answer_digest,
                    }
                ),
                interaction_id=interaction_id,
                interaction_revision=interaction_revision,
                route_fingerprint=route_fingerprint,
                interaction_fingerprint=call.interaction_fingerprint,
                question_id=answer.question_id,
                challenge_digest=challenge_digest,
                answer_digest=answer_digest,
            )
            prior = next(
                (
                    item
                    for item in call.consumed_auth_references
                    if item.reference_digest == binding.reference_digest
                ),
                None,
            )
            if prior is not None and prior != binding:
                raise PermissionError(
                    "authorization reference was already consumed by another challenge"
                )
            verified.append(binding.proof_digest)
            bindings.append(binding)
        return sorted(set(verified)), sorted(
            set(bindings), key=lambda item: (item.question_id, item.reference_digest)
        )

    async def _persist_answer_marker(
        self,
        call: AgentCallLedgerRecord,
        answer_record: DurableHITLAnswerRecord,
    ) -> AgentCallLedgerRecord | None:
        marker = _answer_marker(answer_record)
        if call.answer_applied is not None:
            return call if call.answer_applied == marker else None
        consumed = list(call.consumed_auth_references)
        for binding in answer_record.verified_auth_references:
            prior = next(
                (
                    item
                    for item in consumed
                    if item.reference_digest == binding.reference_digest
                ),
                None,
            )
            if prior is not None and prior != binding:
                raise PermissionError(
                    "authorization reference was already consumed by another challenge"
                )
            if prior is None:
                consumed.append(binding)
        marked = call.model_copy(
            update={
                "answer_applied": marker,
                "consumed_auth_references": consumed,
                "state_version": call.state_version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        persisted = await self._cas_or_load_winner(
            marked, expected_state_version=call.state_version
        )
        return persisted if persisted.answer_applied == marker else None

    async def _ensure_resumed_projection(
        self,
        call: AgentCallLedgerRecord,
        answer_record: DurableHITLAnswerRecord,
    ) -> None:
        if self.run_store is not None:
            run = await self.run_store.load(call.run_id)
            if run is not None and any(
                entry.surface_for_call_record_id == call.call_record_id
                and entry.interaction_id == answer_record.interaction_id
                and entry.state == "pending"
                for batch in run.tool_batches
                for entry in batch.entries
            ):
                # Answers may be captured from REST visibility before the full
                # request/control prefix is acknowledged. Only its existing
                # Kernel owner may finish publication; keep the exact parked
                # ledger state for automatic continuation recovery meanwhile.
                raise RecoverableCheckpointError("surface publication is pending")
        stored = await self.hitl.read_interaction(answer_record.interaction_id)
        if stored is None:
            raise RecoverableCheckpointError(
                "answered HITL interaction is unavailable for public projection"
            )
        interaction, route, _fingerprint = stored
        if (
            route.call_record_id != call.call_record_id
            or route.interaction_revision != answer_record.interaction_revision
        ):
            raise RecoverableCheckpointError(
                "answered HITL route changed before public projection"
            )
        await emit_hitl_resolved_events(
            record=call,
            interaction=interaction,
            interaction_id=answer_record.interaction_id,
            status="responded",
            answers=answer_record.answers,
            answered_by_client_id=answer_record.answered_by_client_id,
            answered_by_person=answer_record.answered_by_person,
            public_secret_values=self.public_secret_values,
            hitl_delivery=self.hitl_delivery,
            run_store=self.run_store,
            canonical_control=self.canonical_hitl_control,
            answer_ref=(
                "answer_"
                + sha256(
                    (
                        f"{answer_record.interaction_id}:"
                        f"{answer_record.interaction_revision}"
                    ).encode()
                ).hexdigest()
            ),
        )

    async def _create_or_replay_command(  # noqa: C901
        self,
        call: AgentCallLedgerRecord,
        answer_record: DurableHITLAnswerRecord,
    ) -> str:
        # The public response and run_resumed boundary must be durable before
        # continuation dispatch can synchronously produce a follow-up challenge.
        # Deterministic delivery identities make this replay-safe.
        if await self._run_blocks_continuation(call):
            return "canceled"
        await self._ensure_resumed_projection(call, answer_record)
        if await self._run_blocks_continuation(call):
            return "canceled"
        if call.continuation_command is not None:
            return await self.recover_call(call_record_id=call.call_record_id)
        binding = await self.bindings.load(call.binding_id)
        if binding is None or (
            binding.binding_digest != call.binding_digest
            or binding.requesting_subject_digest != call.requesting_subject_digest
        ):
            raise PermissionError("frozen continuation binding is unavailable")
        if call.a2a_task_id is None or call.a2a_context_id is None:
            raise ValueError("continuation requires authoritative task/context IDs")
        call = await self._due_for_answer(call)
        claimed = await self._claim(call)
        if claimed is None:
            current = await self.ledger.load_by_record_id(call.call_record_id)
            logger.emit(
                E.HITL_CONTINUATION_CLAIM_REJECTED,
                call_record_id=call.call_record_id,
                conversation_id=call.conversation_id,
                state_version=call.state_version,
                current_state_version=(
                    current.state_version if current is not None else None
                ),
            )
            return current.state if current is not None else "delivery_uncertain"
        if not await self.room_epochs.verify_active(
            claimed.conversation_id, claimed.room_epoch
        ):
            return await self._terminalize_room_inactive(claimed)
        recorded = await self.inbox.load(
            _failure_observation_id(continuation_command_id(claimed, answer_record))
        )
        if recorded is not None:
            # An earlier attempt recorded this answer's failure and stopped
            # before the call CAS. Finish it; never authorize and send again.
            renewed = await self._renew_and_verify(claimed)
            if renewed is None:
                return "delivery_uncertain"
            return await self._finish_continuation_failure(
                renewed,
                recorded,
                updates={
                    "authorization_refresh_attempts": (
                        renewed.authorization_refresh_attempts + 1
                    )
                },
            )
        authorization = await self.authorization.authorize(
            binding=binding,
            requesting_subject_id=answer_record.authenticated_answerer_id,
            conversation_id=claimed.conversation_id,
            room_epoch=claimed.room_epoch,
            resource_refs=[ref.ref_id for ref in claimed.resource_manifest.refs],
        )
        claimed = await self._renew_and_verify(claimed)
        if claimed is None:
            return "delivery_uncertain"
        if authorization == "denied":
            return await self._terminalize_authorization_failure(
                claimed,
                answer_record,
                error_code="continuation_authorization_denied",
                error_message="The continuation is no longer authorized.",
            )
        if authorization == "transient_failure":
            return await self._defer_authorization_refresh(claimed, answer_record)
        command = A2AContinuationCommand(
            command_id=continuation_command_id(claimed, answer_record),
            transport_kind=claimed.transport_kind,
            call_record_id=claimed.call_record_id,
            interaction_id=answer_record.interaction_id,
            interaction_revision=answer_record.interaction_revision,
            answer_digest=answer_record.answer_digest,
            answers=answer_record.answers,
            binding_id=claimed.binding_id,
            binding_digest=claimed.binding_digest,
            requesting_subject_digest=claimed.requesting_subject_digest,
            task_id=claimed.a2a_task_id,
            context_id=claimed.a2a_context_id,
            conversation_id=claimed.conversation_id,
            room_epoch=claimed.room_epoch,
            created_at=answer_record.applied_at,
        )
        resuming = transition_call(
            claimed,
            to_state="resuming",
            updated_at=datetime.now(UTC),
            continuation_command=command,
            continuation_state="pending",
            authorization_refresh_attempts=0,
        )
        persisted = await self._cas_or_load_winner(
            resuming, expected_state_version=claimed.state_version
        )
        if (
            persisted.continuation_command != command
            or persisted.state in TERMINAL_AGENT_CALL_STATES
        ):
            return await self._finalized_state(persisted)
        return await self._deliver(persisted, inspect=False)

    async def claim_parked(
        self, call_record_id: str, interaction_id: str
    ) -> AgentCallLedgerRecord | Literal["moved", "busy"]:
        """Claim a call parked on ``interaction_id`` with nothing in flight.

        A pass on and a reply take this claim while they check and write, so
        they exclude each other. A lost claim is retried; still lost:
        ``busy``. A call no longer parked on the question, or holding a
        continuation command: ``moved``.
        """
        for attempt in range(PARKED_CLAIM_RETRIES + 1):
            if attempt:
                await asyncio.sleep(PARKED_CLAIM_RETRY_SECONDS)
            call = await self.ledger.load_by_record_id(call_record_id)
            if call is None or not _parked_on(call, interaction_id):
                return "moved"
            claimed = await self._claim(await self._due_for_answer(call))
            if claimed is None:
                continue
            if not _parked_on(claimed, interaction_id):
                # The call moved between the read and the claim.
                await self._release_own(claimed)
                return "moved"
            return claimed
        return "busy"

    async def release_claim(self, call: AgentCallLedgerRecord) -> None:
        """Release a claim ``claim_parked`` returned, due now."""
        await self._release_own(call)

    async def commit_reply(  # noqa: C901
        self,
        *,
        call_record_id: str,
        interaction_id: str,
        interaction_fingerprint: str,
        reply_id: str,
        text: str,
        summary: str,
        run_id: str,
    ) -> ReplyCommit:
        """Commit a client's reply onto the call: one CAS, nothing sent.

        The call goes ``resuming`` with the reply's continuation command and
        a durable binding, the state an owner's answer leaves after its
        command CAS. Delivery is continuation delivery's: the request's
        background task, or continuation recovery. The Run is not written.
        """
        text_digest = _digest(text)
        for attempt in range(PARKED_CLAIM_RETRIES + 1):
            if attempt:
                await asyncio.sleep(PARKED_CLAIM_RETRY_SECONDS)
            call = await self.ledger.load_by_record_id(call_record_id)
            if call is None:
                return ReplyCommit("moved")
            decided = _reply_precheck(
                call,
                interaction_id=interaction_id,
                interaction_fingerprint=interaction_fingerprint,
                reply_id=reply_id,
                text_digest=text_digest,
            )
            if decided is not None:
                return decided
            claimed = await self._claim(await self._due_for_answer(call))
            if claimed is not None:
                break
        else:
            return ReplyCommit("busy")
        try:
            refused = await self._reply_refusal(
                claimed,
                interaction_id=interaction_id,
                interaction_fingerprint=interaction_fingerprint,
                reply_id=reply_id,
                text_digest=text_digest,
                run_id=run_id,
            )
        except Exception:
            # A failed read leaves no claim behind for its lease to outlast.
            await self._release_own(claimed)
            raise
        if refused is not None:
            await self._release_own(claimed)
            return refused
        now = datetime.now(UTC)
        assert claimed.interaction_revision is not None
        assert claimed.a2a_task_id is not None and claimed.a2a_context_id is not None
        command_id = "continuation-reply-" + _stable(
            [call_record_id, interaction_id, interaction_fingerprint, reply_id]
        )
        command = A2AContinuationCommand(
            command_id=command_id,
            transport_kind=claimed.transport_kind,
            call_record_id=claimed.call_record_id,
            interaction_id=interaction_id,
            interaction_revision=claimed.interaction_revision,
            answer_digest=text_digest,
            answers=[],
            binding_id=claimed.binding_id,
            binding_digest=claimed.binding_digest,
            requesting_subject_digest=claimed.requesting_subject_digest,
            task_id=claimed.a2a_task_id,
            context_id=claimed.a2a_context_id,
            conversation_id=claimed.conversation_id,
            room_epoch=claimed.room_epoch,
            created_at=now,
            reply_id=reply_id,
            reply_text=text,
        )
        binding = A2AClientReplyBinding(
            reply_id=reply_id,
            command_id=command_id,
            interaction_id=interaction_id,
            interaction_fingerprint=interaction_fingerprint,
            round=len(claimed.client_replies),
            text_digest=text_digest,
            summary=summary,
            committed_at=now,
        )
        resuming = transition_call(
            claimed,
            to_state="resuming",
            updated_at=now,
            continuation_command=command,
            continuation_state="pending",
            continuation_attempts=0,
            client_replies=[*claimed.client_replies, binding],
            claim_owner=None,
            claim_expires_at=None,
            next_attempt_at=None,
        )
        try:
            outcome = await self.ledger.cas(
                resuming, expected_state_version=claimed.state_version
            )
        except Exception:
            await self._release_own(claimed)
            raise
        if outcome in {"accepted", "replayed"}:
            return ReplyCommit("committed", binding)
        latest = await self._release_own(claimed)
        if latest is None:
            return ReplyCommit("moved")
        decided = _reply_precheck(
            latest,
            interaction_id=interaction_id,
            interaction_fingerprint=interaction_fingerprint,
            reply_id=reply_id,
            text_digest=text_digest,
        )
        if decided is not None and decided.outcome in {"replayed", "moved"}:
            return decided
        return ReplyCommit("busy")

    async def _release_own(
        self, claimed: AgentCallLedgerRecord
    ) -> AgentCallLedgerRecord | None:
        """Release the claim ``claimed`` took, if the call still carries it.

        Another writer copies a claim forward with a new version, so a
        release at the claimed version would do nothing and the claim would
        refuse replies, passes on and recovery until its lease ends. The
        owner id is shared by every task, so the claim is this one's only
        while the call carries the lease it set. Returns the call as read.
        """
        latest = await self.ledger.load_by_record_id(claimed.call_record_id)
        if (
            latest is not None
            and latest.claim_owner == self.worker_id
            and _same_lease(latest.claim_expires_at, claimed.claim_expires_at)
        ):
            await self._release(latest)
        return latest

    async def _reply_refusal(
        self,
        claimed: AgentCallLedgerRecord,
        *,
        interaction_id: str,
        interaction_fingerprint: str,
        reply_id: str,
        text_digest: str,
        run_id: str,
    ) -> ReplyCommit | None:
        """Rules 3, 4 and 6 again, on the call as claimed and its Run."""
        decided = _reply_precheck(
            claimed,
            interaction_id=interaction_id,
            interaction_fingerprint=interaction_fingerprint,
            reply_id=reply_id,
            text_digest=text_digest,
        )
        if decided is not None:
            # The call moved between the read and the claim.
            return decided
        if claimed.run_id != run_id or await self._run_blocks_continuation(claimed):
            return ReplyCommit("moved")
        gate = await self._reply_gate(claimed, interaction_id)
        return None if gate is None else ReplyCommit(gate)

    async def _reply_gate(
        self, call: AgentCallLedgerRecord, interaction_id: str
    ) -> Literal["not_held", "busy"] | None:
        """Whether the Run, read under the call's claim, holds this round.

        The call entry must hold the question with no pass on in its current
        round; then the round gate: the entry's fingerprint is the call's and
        its round is the number of replies on the call.
        """
        if self.run_store is None:
            raise RecoverableCheckpointError("a reply needs the Run store")
        run = await self.run_store.load(call.run_id)
        if run is None:
            return "not_held"
        entry = client_question_call_entry(run, call.call_record_id)
        if (
            entry is None
            or entry.held_interaction_id != interaction_id
            or call.interaction_revision is None
            or pass_on_in_round(entry, interaction_id, call.interaction_revision)
        ):
            return "not_held"
        if entry.interaction_fingerprint != call.interaction_fingerprint or (
            entry.client_question_round != len(call.client_replies)
        ):
            return "busy"
        return None

    async def _terminalize_authorization_failure(
        self,
        call: AgentCallLedgerRecord,
        answer_record: DurableHITLAnswerRecord,
        *,
        error_code: str,
        error_message: str,
    ) -> str:
        """End the call through a terminal row, so the Run learns of it.

        No command exists yet; the row is keyed by the id the command would
        have had.
        """
        return await self._end_through_failure_row(
            call,
            self._failure_observation(
                call,
                key=continuation_command_id(call, answer_record),
                error_code=error_code,
                error_message=error_message,
            ),
            updates={
                "authorization_refresh_attempts": (
                    call.authorization_refresh_attempts + 1
                )
            },
        )

    async def _terminalize_room_inactive(self, call: AgentCallLedgerRecord) -> str:
        """End the call directly: a row for an inactive room is never delivered.

        The Run ends with its room.
        """
        error_code = "continuation_room_inactive"
        error_message = "The continuation is no longer authorized."
        result = ToolResult(
            call_id=call.invocation_id,
            tool_name=call.tool_name,
            status="failed",
            content=[],
            artifact_refs=[],
            error_code=error_code,
            error_message=error_message,
        )
        terminal = transition_call(
            call,
            to_state="failed",
            updated_at=datetime.now(UTC),
            terminal_result=result,
            terminal_result_digest=sha256(
                result.model_dump_json().encode()
            ).hexdigest(),
            error_code=error_code,
            error_message=error_message,
            authorization_refresh_attempts=(call.authorization_refresh_attempts + 1),
        )
        persisted = await self._cas_or_load_winner(
            terminal, expected_state_version=call.state_version
        )
        return await self._finalized_state(persisted)

    async def _defer_authorization_refresh(
        self,
        call: AgentCallLedgerRecord,
        answer_record: DurableHITLAnswerRecord,
    ) -> str:
        attempts = call.authorization_refresh_attempts + 1
        if attempts >= call.runtime_policy.max_authorization_refresh_attempts:
            return await self._terminalize_authorization_failure(
                call,
                answer_record,
                error_code="continuation_authorization_unavailable",
                error_message="Continuation authorization could not be refreshed.",
            )
        delay = min(
            call.runtime_policy.retry_backoff_initial_seconds * (2 ** (attempts - 1)),
            call.runtime_policy.retry_backoff_max_seconds,
        )
        deferred = call.model_copy(
            update={
                "authorization_refresh_attempts": attempts,
                "claim_owner": None,
                "claim_expires_at": None,
                "next_attempt_at": datetime.now(UTC) + timedelta(seconds=delay),
                "state_version": call.state_version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        persisted = await self._cas_or_load_winner(
            deferred, expected_state_version=call.state_version
        )
        if persisted.state in TERMINAL_AGENT_CALL_STATES:
            return await self._finalized_state(persisted)
        return "delivery_uncertain"

    async def _deliver(  # noqa: C901
        self, call: AgentCallLedgerRecord, *, inspect: bool
    ) -> str:
        command = call.continuation_command
        if await self._run_blocks_continuation(call):
            await self._release(call)
            return "canceled"
        if command is None:
            await self._release(call)
            return call.state
        if (
            command.binding_id != call.binding_id
            or command.binding_digest != call.binding_digest
            or command.requesting_subject_digest != call.requesting_subject_digest
        ):
            await self._release(call)
            raise PermissionError("continuation command identity changed")
        if call.continuation_state in {"dispatching", "delivery_uncertain"}:
            recorded = await self.inbox.load(
                _failure_observation_id(command.command_id)
            )
            if recorded is not None:
                # An earlier attempt recorded this command's failure and did
                # not end the call. Finish it; never inspect or expire.
                renewed = await self._renew_and_verify(call)
                if renewed is None:
                    return "delivery_uncertain"
                return await self._finish_continuation_failure(
                    renewed, recorded, updates={"continuation_state": "accepted"}
                )
        if (
            inspect
            and call.continuation_attempts
            >= call.runtime_policy.max_uncertain_inspection_attempts
        ):
            return await self._expire(call)
        call = await self._renew_and_verify(call)
        if call is None:
            return "delivery_uncertain"
        dispatching = call.model_copy(
            update={
                "continuation_state": (
                    "delivery_uncertain" if inspect else "dispatching"
                ),
                "continuation_attempts": call.continuation_attempts + 1,
                "state_version": call.state_version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        persisted = await self._cas_or_load_winner(
            dispatching, expected_state_version=call.state_version
        )
        if persisted != dispatching:
            return await self._finalized_state(persisted)
        call = persisted
        try:
            receipt, call = await self._run_fenced_continuation(
                call, command, inspect=inspect
            )
        except AgentCardContractError:
            latest = await self.ledger.load_by_record_id(call.call_record_id)
            if latest is not None and latest.claim_owner == self.worker_id:
                call = latest
            renewed = await self._renew_and_verify(call)
            if renewed is None:
                return "delivery_uncertain"
            return await self._terminalize_continuation_transport_failure(
                renewed,
                error_code="agent_card_contract_error",
                error_message="Agent Card could not be resolved.",
            )
        except RecoverableTransportError:
            latest = await self.ledger.load_by_record_id(call.call_record_id)
            if latest is not None and latest.claim_owner == self.worker_id:
                call = latest
            renewed = await self._renew_and_verify(call)
            if renewed is None:
                return "delivery_uncertain"
            if inspect:
                return await self._mark_uncertain(renewed)
            return await self._retry_safe_continuation(renewed)
        except (
            RecoverableAdapterError,
            AmbiguousRemoteEffectError,
            TimeoutError,
        ):
            latest = await self.ledger.load_by_record_id(call.call_record_id)
            if latest is not None and latest.claim_owner == self.worker_id:
                call = latest
            renewed = await self._renew_and_verify(call)
            if renewed is None:
                return "delivery_uncertain"
            return await self._mark_uncertain(renewed)
        if receipt.terminal_observation is not None:
            observation = receipt.terminal_observation
            if observation.call_record_id is None:
                observation = observation.model_copy(
                    update={"call_record_id": call.call_record_id}
                )
            _, inbox_record = await self.observations.record(observation)
            call = await self._renew_and_verify(call)
            if call is None:
                return "delivery_uncertain"
            if not inspect:
                call = acknowledge_reply(call, at=datetime.now(UTC))
            observation = inbox_record.observation
            if (
                observation.event_kind != "terminal"
                or observation.artifact_refs
                or inbox_record.state == "claimed"
                or inbox_record.delivery_route == "observation_sink"
            ):
                return await self._mark_uncertain(call)
            terminal = apply_observation(
                call,
                observation,
                recent_limit=call.runtime_policy.recent_observation_id_limit,
            )
            if terminal.continuation_command is not None:
                terminal = terminal.model_copy(
                    update={"continuation_state": "accepted"}
                )
            persisted = await self._cas_or_load_winner(
                terminal, expected_state_version=call.state_version
            )
            if (
                inbox_record.delivery_route == "unresolved"
                and inbox_record.delivery_state == "pending"
                and persisted.terminal_result_digest is not None
                and observation.observation_id in persisted.recent_observation_ids
                and persisted.terminal_result_digest == terminal.terminal_result_digest
            ):
                await self.observations.mark_executor_outcome(
                    observation.observation_id,
                    outcome_digest=persisted.terminal_result_digest,
                )
            return await self._finalized_state(persisted)
        if (
            receipt.outcome == "interaction"
            and receipt.interaction_observation is not None
        ):
            if _repeats_answered_challenge(call, receipt.interaction_observation):
                if inspect:
                    # Inspection cannot prove whether an ambiguous send was
                    # accepted. Never convert the old challenge into permission
                    # to repeat the remote effect.
                    return await self._mark_uncertain(call)
                # A synchronous continuation response proves that the Agent
                # received the answer. Returning the exact answered challenge
                # is an Agent no-progress terminal, not delivery uncertainty and
                # not a new questionnaire round.
                return await self._fail_no_progress(call)
            if inspect and unproven_re_ask(call, receipt.interaction_observation):
                # The replied question again, before any proof that the
                # Agent got the reply: a stale snapshot. Record nothing.
                return await self._mark_uncertain(call)
            if await repeats_superseded_question(
                call, receipt.interaction_observation, self.hitl
            ):
                # The Agent asks again a question this call moved past:
                # parked, it would hang on an interaction that can never be
                # activated again (#332). Fail the call instead.
                return await self._fail_repeated_question(
                    call, receipt.interaction_observation, acknowledge=not inspect
                )
            if not inspect:
                call = acknowledge_reply(call, at=datetime.now(UTC))
            if _blocks_untyped_interaction_completion(
                call, receipt.interaction_observation
            ):
                return await self._mark_uncertain(call)
            return await self._park_interaction(
                call, receipt.interaction_observation, acknowledge=not inspect
            )
        if receipt.outcome == "accepted":
            # Healthy still-working receipt is not delivery uncertainty —
            # reset the inspection budget so ordinary polls cannot expire
            # a live remote task. The task left the question, so a reply
            # was received.
            call = acknowledge_reply(call, at=datetime.now(UTC))
            if call.state == "working":
                # Recovery can re-enter an already-working call whose
                # continuation was accepted. Reschedule without an illegal
                # working -> working transition.
                rescheduled = call.model_copy(
                    update={
                        "continuation_state": "accepted",
                        "continuation_attempts": 0,
                        "claim_owner": None,
                        "claim_expires_at": None,
                        "next_attempt_at": datetime.now(UTC)
                        + timedelta(seconds=self.policy.retry_backoff_initial_seconds),
                        "state_version": call.state_version + 1,
                        "updated_at": datetime.now(UTC),
                    }
                )
                persisted = await self._cas_or_load_winner(
                    rescheduled, expected_state_version=call.state_version
                )
                return await self._finalized_state(persisted)
            working = transition_call(
                call,
                to_state="working",
                updated_at=datetime.now(UTC),
                continuation_state="accepted",
                continuation_attempts=0,
                claim_owner=None,
                claim_expires_at=None,
                next_attempt_at=datetime.now(UTC)
                + timedelta(seconds=self.policy.retry_backoff_initial_seconds),
            )
            persisted = await self._cas_or_load_winner(
                working, expected_state_version=call.state_version
            )
            return await self._finalized_state(persisted)
        return await self._mark_uncertain(call)

    async def _park_interaction(
        self,
        call: AgentCallLedgerRecord,
        observation: NormalizedA2AObservation,
        *,
        acknowledge: bool = False,
    ) -> str:
        if observation.call_record_id is None:
            observation = observation.model_copy(
                update={"call_record_id": call.call_record_id}
            )
        prior_interaction_id = call.pending_interaction_id
        if prior_interaction_id is None and call.answer_applied is not None:
            prior_interaction_id = call.answer_applied.interaction_id
        _, inbox_record = await self.observations.record(observation)
        call = await self._renew_and_verify(call)
        if call is None:
            return "delivery_uncertain"
        if acknowledge:
            call = acknowledge_reply(call, at=datetime.now(UTC))
        observation = inbox_record.observation
        if _blocks_untyped_interaction_completion(call, observation):
            # Continuation mid-flight can observe input_required after the A2A
            # server clears status.message (metadata lost). Completing that as
            # an untyped tool result lets the kernel narrate the ask as a final
            # answer and kills multi-round HITL. Stay uncertain so recovery
            # can resend / wait for a typed challenge.
            return await self._mark_uncertain(call)
        try:
            persisted, kind = await park_call_for_interaction(
                call=call,
                observation=observation,
                hitl=self.hitl,
                cas=self._cas_or_load_winner_for_park,
            )
        except RecoverableCheckpointError:
            return await self._mark_uncertain(call)
        if kind == "typed_waiting":
            await self._after_typed_park(
                persisted,
                observation,
                prior_interaction_id=prior_interaction_id,
            )
        elif kind in {"untyped_completed", "invalid_failed"}:
            await self._mark_parked_terminal_outcome(persisted, observation)
        return await self._finalized_state(persisted)

    async def _cas_or_load_winner_for_park(
        self, candidate: AgentCallLedgerRecord, expected: int
    ) -> AgentCallLedgerRecord:
        return await self._cas_or_load_winner(
            candidate, expected_state_version=expected
        )

    async def _after_typed_park(
        self,
        persisted: AgentCallLedgerRecord,
        observation: NormalizedA2AObservation,
        *,
        prior_interaction_id: str | None,
    ) -> None:
        if persisted.pending_interaction_id is None:
            return
        raw_spec = observation.interaction_spec
        if raw_spec is None:
            return
        interaction = A2AInteractionSpec.model_validate(raw_spec)
        interaction_fingerprint = _digest_json(interaction.model_dump(mode="json"))
        waiting_state = (
            observation.event_kind
            if observation.event_kind in {"input_required", "auth_required"}
            else "input_required"
        )
        if (
            persisted.state != waiting_state
            or persisted.pending_interaction_id != interaction.interaction_id
            or persisted.interaction_fingerprint != interaction_fingerprint
        ):
            # A concurrent CAS winner may still point at an older parked
            # questionnaire. Never publish the losing observation's questions
            # under that settled interaction identity; recovery will process a
            # later observation or terminalize the call without corrupting the
            # canonical snapshot inventory.
            return
        await self.observations.mark_ledger_applied(observation.observation_id)
        if (
            prior_interaction_id is not None
            and prior_interaction_id != persisted.pending_interaction_id
        ):
            with suppress(Exception):
                await self.hitl.abandon(
                    prior_interaction_id,
                    call_record_id=persisted.call_record_id,
                    reason="superseded_by_new_interaction",
                )
        # A distinct continuation challenge re-enters model-first decision.
        # Keep it private here: the exact observation is delivered back to the
        # kernel, which assigns a fresh presentation identity. The Supervisor
        # can continue the Agent, explicitly forward its questions, or finish
        # without tools after closing unused interactions. Publishing here
        # would bypass that decision.

    async def _mark_parked_terminal_outcome(
        self,
        persisted: AgentCallLedgerRecord,
        observation: NormalizedA2AObservation,
    ) -> None:
        if (
            persisted.terminal_result_digest is None
            or observation.observation_id not in persisted.recent_observation_ids
        ):
            return
        with suppress(Exception):
            await self.observations.mark_executor_outcome(
                observation.observation_id,
                outcome_digest=persisted.terminal_result_digest,
            )

    async def _fail_no_progress(self, call: AgentCallLedgerRecord) -> str:
        command = call.continuation_command
        assert command is not None
        observed_at = datetime.now(UTC)
        observation = NormalizedA2AObservation(
            observation_id=f"continuation-no-progress-{command.command_id}",
            call_record_id=call.call_record_id,
            source_kind="inspection",
            source_identity=f"continuation-no-progress:{command.command_id}",
            binding_scope=call.endpoint_scope_digest,
            event_kind="terminal",
            observed_at=observed_at,
            task_id=call.a2a_task_id,
            context_id=call.a2a_context_id,
            status="failed",
            content=[
                TextPart(
                    text="The Agent repeated an answered input request without making progress."
                )
            ],
            error_code="agent_interaction_no_progress",
            error_message="The Agent repeated the answered interaction.",
        )
        _, inbox_record = await self.observations.record(observation)
        renewed = await self._renew_and_verify(call)
        if renewed is None:
            return "delivery_uncertain"
        observation = inbox_record.observation
        if (
            observation.event_kind != "terminal"
            or observation.artifact_refs
            or inbox_record.state == "claimed"
            or inbox_record.delivery_route == "observation_sink"
        ):
            return await self._mark_uncertain(renewed)
        failed = apply_observation(
            renewed,
            observation,
            recent_limit=renewed.runtime_policy.recent_observation_id_limit,
        )
        failed = failed.model_copy(update={"continuation_state": "accepted"})
        persisted = await self._cas_or_load_winner(
            failed, expected_state_version=renewed.state_version
        )
        if (
            inbox_record.delivery_route == "unresolved"
            and inbox_record.delivery_state == "pending"
            and persisted.terminal_result_digest is not None
            and observation.observation_id in persisted.recent_observation_ids
            and persisted.terminal_result_digest == failed.terminal_result_digest
        ):
            await self.observations.mark_executor_outcome(
                observation.observation_id,
                outcome_digest=persisted.terminal_result_digest,
            )
        return await self._finalized_state(persisted)

    async def _fail_repeated_question(
        self,
        call: AgentCallLedgerRecord,
        observation: NormalizedA2AObservation,
        *,
        acknowledge: bool,
    ) -> str:
        """Fail the call for a repeated superseded question, as no-progress."""

        async def fence(
            current: AgentCallLedgerRecord,
        ) -> AgentCallLedgerRecord | None:
            renewed = await self._renew_and_verify(current)
            if renewed is not None and acknowledge:
                # A synchronous response proves the reply arrived.
                renewed = acknowledge_reply(renewed, at=datetime.now(UTC))
            return renewed

        async def cas(
            candidate: AgentCallLedgerRecord, expected: int
        ) -> AgentCallLedgerRecord:
            return await self._cas_or_load_winner(
                candidate, expected_state_version=expected
            )

        outcome, persisted = await fail_repeated_question(
            call,
            observation,
            observations=self.observations,
            fence=fence,
            cas=cas,
        )
        if persisted is None:
            return "delivery_uncertain"
        if outcome == "refused":
            return await self._mark_uncertain(persisted)
        return await self._finalized_state(persisted)

    async def _expire(self, call: AgentCallLedgerRecord) -> str:
        command = call.continuation_command
        assert command is not None
        observation = NormalizedA2AObservation(
            observation_id=f"continuation-expired-{command.command_id}",
            call_record_id=call.call_record_id,
            source_kind="inspection",
            source_identity=f"continuation-expired:{command.command_id}",
            binding_scope=call.endpoint_scope_digest,
            event_kind="terminal",
            observed_at=datetime.now(UTC),
            task_id=call.a2a_task_id,
            context_id=call.a2a_context_id,
            status="expired",
            content=[TextPart(text="The Agent continuation could not be reconciled.")],
            error_code="continuation_uncertainty_exhausted",
            error_message="Continuation delivery could not be reconciled.",
        )
        _, inbox_record = await self.observations.record(observation)
        renewed = await self._renew_and_verify(call)
        if renewed is None:
            return "delivery_uncertain"
        observation = inbox_record.observation
        if (
            observation.event_kind != "terminal"
            or observation.artifact_refs
            or inbox_record.state == "claimed"
            or inbox_record.delivery_route == "observation_sink"
        ):
            return await self._mark_uncertain(renewed)
        expired = apply_observation(
            renewed,
            observation,
            recent_limit=renewed.runtime_policy.recent_observation_id_limit,
        )
        if expired.continuation_command is not None:
            expired = expired.model_copy(update={"continuation_state": "accepted"})
        persisted = await self._cas_or_load_winner(
            expired, expected_state_version=renewed.state_version
        )
        if (
            inbox_record.delivery_route == "unresolved"
            and inbox_record.delivery_state == "pending"
            and persisted.terminal_result_digest is not None
            and observation.observation_id in persisted.recent_observation_ids
            and persisted.terminal_result_digest == expired.terminal_result_digest
        ):
            await self.observations.mark_executor_outcome(
                observation.observation_id,
                outcome_digest=persisted.terminal_result_digest,
            )
        return await self._finalized_state(persisted)

    async def _terminalize_continuation_transport_failure(
        self,
        call: AgentCallLedgerRecord,
        *,
        error_code: str,
        error_message: str,
    ) -> str:
        """End the call through a terminal row, so the Run learns of it."""
        command = call.continuation_command
        assert command is not None
        return await self._end_through_failure_row(
            call,
            self._failure_observation(
                call,
                key=command.command_id,
                error_code=error_code,
                error_message=error_message,
            ),
            updates={"continuation_state": "accepted"},
        )

    def _failure_observation(
        self,
        call: AgentCallLedgerRecord,
        *,
        key: str,
        error_code: str,
        error_message: str,
    ) -> NormalizedA2AObservation:
        return NormalizedA2AObservation(
            observation_id=_failure_observation_id(key),
            call_record_id=call.call_record_id,
            source_kind="inspection",
            source_identity=f"continuation-failed:{key}",
            binding_scope=call.endpoint_scope_digest,
            event_kind="terminal",
            observed_at=datetime.now(UTC),
            task_id=call.a2a_task_id,
            context_id=call.a2a_context_id,
            status="failed",
            content=[],
            error_code=error_code,
            error_message=error_message,
        )

    async def _end_through_failure_row(
        self,
        call: AgentCallLedgerRecord,
        observation: NormalizedA2AObservation,
        *,
        updates: dict[str, object],
    ) -> str:
        """Record the failure row, then end the call from it, as ``_expire`` does.

        A stop after the row leaves it pending: the observations phase, or
        the claim's next owner, ends the call from it.
        """
        _, inbox_record = await self.observations.record(observation)
        renewed = await self._renew_and_verify(call)
        if renewed is None:
            return "delivery_uncertain"
        return await self._finish_continuation_failure(
            renewed, inbox_record, updates=updates
        )

    async def _finish_continuation_failure(
        self,
        call: AgentCallLedgerRecord,
        inbox_record: A2AObservationInboxRecord,
        *,
        updates: dict[str, object],
    ) -> str:
        observation = inbox_record.observation
        if (
            observation.event_kind != "terminal"
            or observation.artifact_refs
            or inbox_record.state == "claimed"
            or inbox_record.delivery_route == "observation_sink"
        ):
            # The ingress already holds the row and ends the call from it.
            # The call may have no command, so it is not marked uncertain.
            await self._release(call)
            return call.state
        failed = apply_observation(
            call,
            observation,
            recent_limit=call.runtime_policy.recent_observation_id_limit,
        ).model_copy(update=updates)
        persisted = await self._cas_or_load_winner(
            failed, expected_state_version=call.state_version
        )
        if (
            inbox_record.delivery_route == "unresolved"
            and inbox_record.delivery_state == "pending"
            and persisted.terminal_result_digest is not None
            and observation.observation_id in persisted.recent_observation_ids
            and persisted.terminal_result_digest == failed.terminal_result_digest
        ):
            try:
                await self.observations.mark_executor_outcome(
                    observation.observation_id,
                    outcome_digest=persisted.terminal_result_digest,
                )
            except ObservationIngressError:
                # The observations phase took the row after the call CAS;
                # it delivers the row. The call is final either way.
                logger.emit(
                    E.HITL_CONTINUATION_FAILURE_ROW_TAKEN,
                    call_record_id=log_id(call.call_record_id),
                    observation_id=log_id(observation.observation_id),
                )
        return await self._finalized_state(persisted)

    async def _retry_safe_continuation(self, call: AgentCallLedgerRecord) -> str:
        if call.continuation_attempts >= call.runtime_policy.max_transport_attempts:
            return await self._terminalize_continuation_transport_failure(
                call,
                error_code="agent_card_transport_unavailable",
                error_message="Agent Card remained unavailable after bounded retries.",
            )
        delay = min(
            call.runtime_policy.retry_backoff_initial_seconds
            * (2 ** max(call.continuation_attempts - 1, 0)),
            call.runtime_policy.retry_backoff_max_seconds,
        )
        retry = call.model_copy(
            update={
                "continuation_state": "pending",
                "claim_owner": None,
                "claim_expires_at": None,
                "next_attempt_at": datetime.now(UTC) + timedelta(seconds=delay),
                "state_version": call.state_version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        persisted = await self._cas_or_load_winner(
            retry, expected_state_version=call.state_version
        )
        return await self._finalized_state(persisted)

    async def _mark_uncertain(self, call: AgentCallLedgerRecord) -> str:
        if call.state == "resuming":
            uncertain = transition_call(
                call,
                to_state="delivery_uncertain",
                updated_at=datetime.now(UTC),
                continuation_state="delivery_uncertain",
                claim_owner=None,
                claim_expires_at=None,
                next_attempt_at=datetime.now(UTC)
                + timedelta(seconds=self.policy.retry_backoff_initial_seconds),
            )
        else:
            uncertain = call.model_copy(
                update={
                    "continuation_state": "delivery_uncertain",
                    "claim_owner": None,
                    "claim_expires_at": None,
                    "next_attempt_at": datetime.now(UTC)
                    + timedelta(seconds=self.policy.retry_backoff_initial_seconds),
                    "state_version": call.state_version + 1,
                    "updated_at": datetime.now(UTC),
                }
            )
        persisted = await self._cas_or_load_winner(
            uncertain, expected_state_version=call.state_version
        )
        return await self._finalized_state(persisted)

    async def _finalized_state(self, record: AgentCallLedgerRecord) -> str:
        if record.state in TERMINAL_AGENT_CALL_STATES:
            await self.terminal_interactions.finalize(record)
        return record.state

    async def _cas_or_load_winner(
        self,
        candidate: AgentCallLedgerRecord,
        *,
        expected_state_version: int,
    ) -> AgentCallLedgerRecord:
        outcome = await self.ledger.cas(
            candidate, expected_state_version=expected_state_version
        )
        if outcome in {"accepted", "replayed"}:
            return candidate
        winner = await self.ledger.load_by_record_id(candidate.call_record_id)
        if winner is None:
            raise RecoverableCheckpointError(
                "continuation CAS winner could not be classified"
            )
        return winner

    async def _due_for_answer(
        self, call: AgentCallLedgerRecord
    ) -> AgentCallLedgerRecord:
        """Make a parked call claimable now that its answer is recorded.

        Call recovery reschedules parked calls for their next status poll. That
        schedule must not refuse the owner's answer: clear it unless another
        worker holds a live claim, which then owns the call until it expires.
        An authorization-refresh backoff is a real retry delay and is kept.
        """
        now = datetime.now(UTC)
        if (
            call.state not in {"input_required", "auth_required"}
            or call.authorization_refresh_attempts
            or call.next_attempt_at is None
            or call.next_attempt_at <= now
            or (call.claim_expires_at is not None and call.claim_expires_at > now)
        ):
            return call
        due = call.model_copy(
            update={
                "next_attempt_at": None,
                "state_version": call.state_version + 1,
                "updated_at": now,
            }
        )
        try:
            return await self._cas_or_load_winner(
                due, expected_state_version=call.state_version
            )
        except RecoverableCheckpointError:
            return call

    async def _claim(self, call: AgentCallLedgerRecord) -> AgentCallLedgerRecord | None:
        now = datetime.now(UTC)
        return await self.ledger.claim(
            call.call_record_id,
            expected_state_version=call.state_version,
            owner_id=self.worker_id,
            lease_expires_at=now + timedelta(seconds=self.policy.claim_lease_seconds),
            claimed_at=now,
        )

    async def _renew_and_verify(
        self, call: AgentCallLedgerRecord
    ) -> AgentCallLedgerRecord | None:
        now = datetime.now(UTC)
        renewed = await self.ledger.renew(
            call.call_record_id,
            expected_state_version=call.state_version,
            owner_id=self.worker_id,
            lease_expires_at=now + timedelta(seconds=self.policy.claim_lease_seconds),
            renewed_at=now,
        )
        if renewed is None:
            return None
        if not await self.room_epochs.verify_active(
            renewed.conversation_id, renewed.room_epoch
        ):
            return None
        return renewed

    async def _run_blocks_continuation(self, call: AgentCallLedgerRecord) -> bool:
        if self.run_store is None:
            return False
        run = await self.run_store.load(call.run_id)
        return run is None or run.status in {"canceling", *TERMINAL_RUN_STATUSES}

    async def _run_fenced_continuation(
        self,
        call: AgentCallLedgerRecord,
        command: A2AContinuationCommand,
        *,
        inspect: bool,
    ) -> tuple[Any, AgentCallLedgerRecord]:
        current_record = [call]
        stop_heartbeat = asyncio.Event()

        async def _heartbeat_loop() -> None:
            interval = self.policy.claim_renew_interval_seconds

            while not stop_heartbeat.is_set():
                try:
                    await asyncio.wait_for(stop_heartbeat.wait(), timeout=interval)
                    break
                except TimeoutError:
                    pass
                if stop_heartbeat.is_set():
                    break
                renewed = await self._renew_and_verify(current_record[0])
                if renewed is None:
                    break
                current_record[0] = renewed

        if await self._run_blocks_continuation(call):
            raise RecoverableCheckpointError(
                "owning Run blocks HITL continuation dispatch"
            )
        heartbeat_task = asyncio.create_task(_heartbeat_loop())
        continuation_task = asyncio.create_task(
            self.dispatch.inspect_continuation(command)
            if inspect
            else self.dispatch.continue_task(command)
        )

        try:
            done, _ = await asyncio.wait(
                {continuation_task, heartbeat_task}, return_when=asyncio.FIRST_COMPLETED
            )

            if not stop_heartbeat.is_set() and continuation_task not in done:
                raise RecoverableAdapterError(
                    "claim lease or room epoch was lost during continuation"
                )

            receipt = await continuation_task
            return receipt, current_record[0]
        finally:
            stop_heartbeat.set()
            for task in (continuation_task, heartbeat_task):
                if not task.done():
                    task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(
                    continuation_task, heartbeat_task, return_exceptions=True
                )

    async def _release(self, call: AgentCallLedgerRecord) -> None:
        await self.ledger.release(
            call.call_record_id,
            expected_state_version=call.state_version,
            owner_id=self.worker_id,
            next_attempt_at=datetime.now(UTC),
            released_at=datetime.now(UTC),
        )


def _same_lease(stored: datetime | None, taken: datetime | None) -> bool:
    """The same lease; a stored time keeps milliseconds only."""
    return (
        stored is not None
        and taken is not None
        and abs((stored - taken).total_seconds()) < 0.001
    )


def _parked_on(call: AgentCallLedgerRecord, interaction_id: str) -> bool:
    """Parked on the question with nothing in flight and an addressable task."""
    return (
        call.state in {"input_required", "auth_required"}
        and call.pending_interaction_id == interaction_id
        and call.continuation_command is None
        and call.answer_applied is None
        and call.a2a_task_id is not None
        and call.a2a_context_id is not None
    )


def _reply_precheck(
    call: AgentCallLedgerRecord,
    *,
    interaction_id: str,
    interaction_fingerprint: str,
    reply_id: str,
    text_digest: str,
) -> ReplyCommit | None:
    """Steps 1 and 2 of the commit: a bound ``reply_id``, the call, the limits."""
    bound = next(
        (item for item in call.client_replies if item.reply_id == reply_id), None
    )
    if bound is not None:
        if bound.interaction_id == interaction_id and bound.text_digest == text_digest:
            return ReplyCommit("replayed", bound)
        return ReplyCommit("conflict")
    if (
        not _parked_on(call, interaction_id)
        or call.interaction_fingerprint != interaction_fingerprint
    ):
        return ReplyCommit("moved")
    to_question = sum(
        1
        for item in call.client_replies
        if item.interaction_id == interaction_id
        and item.interaction_fingerprint == interaction_fingerprint
    )
    if (
        to_question >= REPLIES_PER_QUESTION
        or len(call.client_replies) >= REPLIES_PER_CALL
    ):
        return ReplyCommit("limit")
    return None


def _repeats_answered_challenge(
    call: AgentCallLedgerRecord, observation: NormalizedA2AObservation
) -> bool:
    """Return whether the Agent repeated the exact challenge already answered."""
    marker = call.answer_applied
    if marker is None or call.continuation_command is None:
        return False
    if observation.event_kind not in {"input_required", "auth_required"}:
        return False
    raw = observation.interaction_spec
    if not isinstance(raw, dict):
        return False
    try:
        interaction = A2AInteractionSpec.model_validate(raw)
    except (TypeError, ValueError):
        return False
    fingerprint = _digest_json(interaction.model_dump(mode="json"))
    return (
        interaction.interaction_id == marker.interaction_id
        and fingerprint == call.interaction_fingerprint
    )


def _blocks_untyped_interaction_completion(
    call: AgentCallLedgerRecord, observation: NormalizedA2AObservation
) -> bool:
    """Block untyped completion while a HITL continuation is still in flight."""
    if not continuation_in_flight(call):
        return False
    if observation.event_kind not in {"input_required", "auth_required"}:
        return False
    return observation.interaction_spec is None


def _answer_predates_park(
    call: AgentCallLedgerRecord, answer_record: DurableHITLAnswerRecord
) -> bool:
    """On a call with client replies, the answer is older than the latest park."""
    if not call.client_replies or call.parked_at is None:
        return False
    return ensure_utc(answer_record.applied_at) < ensure_utc(call.parked_at)


def _answer_marker(record: DurableHITLAnswerRecord) -> HITLAnswerAppliedMarker:
    return HITLAnswerAppliedMarker(
        interaction_id=record.interaction_id,
        interaction_revision=record.interaction_revision,
        route_fingerprint=record.route_fingerprint,
        answer_digest=record.answer_digest,
        answerer_digest=_digest(record.authenticated_answerer_id),
        verified_auth_reference_digests=record.verified_auth_reference_digests,
        verified_auth_references=record.verified_auth_references,
        applied_at=record.applied_at,
    )


def continuation_command_id(
    call: AgentCallLedgerRecord, answer_record: DurableHITLAnswerRecord
) -> str:
    """The continuation command's id, which also keys its failure row."""
    return "continuation-" + _stable(
        [
            call.call_record_id,
            answer_record.interaction_id,
            str(answer_record.interaction_revision),
            answer_record.answer_digest,
        ]
    )


def _failure_observation_id(key: str) -> str:
    return f"continuation-failed-{key}"


def _stable(parts: list[str]) -> str:
    return _digest_json(parts)


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def reply_text_digest(text: str) -> str:
    """The digest a reply binding keeps of the reply's text."""
    return _digest(text)


def _digest_json(value: object) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(canonical.encode()).hexdigest()
