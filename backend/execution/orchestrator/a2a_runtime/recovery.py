"""Leased recovery services for the orchestrator A2A runtime."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import uuid4

from common.dto.hitl import A2AInteractionSpec
from common.observability import events as E
from common.observability.logging import log_id
from common.utils.logger import get_logger

from ..kernel import KernelConflict
from ..models import TextPart
from ..persistence import TERMINAL_RUN_STATUSES
from ..ports import InvocationCheckpointReader
from ..public_text import SecretValuesSource, bind_secret_values
from .cancellation import A2ACancellationCoordinator
from .errors import (
    AgentCardContractError,
    AmbiguousRemoteEffectError,
    RecoverableAdapterError,
    RecoverableCheckpointError,
    RecoverableTransportError,
)
from .hitl import A2AContinuationCoordinator
from .ingress import A2AObservationProcessor
from .interaction_outcome import (
    CanonicalHITLControlPublisher,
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
    A2ADispatchCommand,
    A2AObservationInboxRecord,
    A2ARuntimePolicy,
    AgentCallLedgerRecord,
    MaterializedResourcePart,
    NormalizedA2AObservation,
)
from .ports import (
    A2ADispatchPort,
    AgentCallLedgerStore,
    HITLApplicationPort,
    NormalizedObservationRecorder,
    ObservationInboxStore,
    RoomEpochStore,
)

logger = get_logger(__name__)

# States whose own protocol bounds them; the frozen call deadline never expires
# them.
_DEADLINE_EXEMPT_STATES = frozenset(
    {
        "dispatching",
        "delivery_uncertain",
        "resuming",
        "cancel_pending",
        "input_required",
        "auth_required",
    }
)

RecoverDispatch = Callable[[AgentCallLedgerRecord], Awaitable[None]]
RecoverPhase = Callable[[], Awaitable[None]]


class A2ACallRecoveryService:
    def __init__(
        self,
        *,
        ledger: AgentCallLedgerStore,
        checkpoints: InvocationCheckpointReader,
        room_epochs: RoomEpochStore,
        dispatch: A2ADispatchPort,
        observations: NormalizedObservationRecorder,
        recover_dispatch: RecoverDispatch,
        hitl: HITLApplicationPort,
        policy: A2ARuntimePolicy | None = None,
        worker_id: str = "a2a-call-recovery",
        hitl_delivery: Any | None = None,
        run_store: Any | None = None,
        canonical_hitl_control: CanonicalHITLControlPublisher | None = None,
        cancellation: A2ACancellationCoordinator | None = None,
        public_secret_values: SecretValuesSource = (),
        call_wait_ceiling: timedelta = timedelta(hours=168),
    ) -> None:
        self.ledger = ledger
        self.checkpoints = checkpoints
        self.room_epochs = room_epochs
        self.dispatch = dispatch
        self.observations = observations
        self.recover_dispatch = recover_dispatch
        self.policy = policy or A2ARuntimePolicy()
        self.worker_id = worker_id
        self.hitl = hitl
        self.hitl_delivery = hitl_delivery
        self.run_store = run_store
        self.canonical_hitl_control = canonical_hitl_control
        # Closes the open calls of Runs that already ended.
        self.cancellation = cancellation
        self._public_secret_values = bind_secret_values(public_secret_values)
        self.call_wait_ceiling = call_wait_ceiling

    @property
    def public_secret_values(self) -> tuple[str, ...]:
        return self._public_secret_values()

    @public_secret_values.setter
    def public_secret_values(self, value: SecretValuesSource) -> None:
        self._public_secret_values = bind_secret_values(value)

    async def recover_due(self, *, due_at: datetime) -> int:
        records = await self.ledger.list_due(
            due_at=due_at, limit=self.policy.recovery_batch_limit
        )
        recovered = 0
        for record in records:
            try:
                await self.recover_call(record, now=due_at)
                current = await self.ledger.load_by_record_id(record.call_record_id)
            except RecoverableAdapterError:
                continue
            if _general_call_recovery_progressed(record, current, due_at=due_at):
                recovered += 1
        return recovered

    async def recover_call(  # noqa: C901
        self, record: AgentCallLedgerRecord, *, now: datetime
    ) -> bool:
        current = await self.ledger.load_by_record_id(record.call_record_id)
        if current is None or current.state_version != record.state_version:
            return False
        if await self._close_if_run_ended(current):
            return True
        if await self._run_blocks_dispatch(current):
            return False
        if (
            current.state in {"input_required", "auth_required"}
            and current.answer_applied is not None
            and current.continuation_command is None
        ):
            # An applied answer whose continuation was not dispatched belongs
            # to the continuation phase, which runs after this one. Leave it
            # due; re-scheduling it here would strand the owner's answer.
            return False
        if (
            current.state == "accepted"
            and now - current.accepted_at
            < timedelta(seconds=current.runtime_policy.orphan_acceptance_ttl_seconds)
            and not await self._acceptance_checkpointed(current)
        ):
            # Its owner may still checkpoint the acceptance and claim the
            # call. Leave it untouched until the orphan time: a claim or a
            # later next attempt here would refuse the owner's claim.
            return False
        claimed = await self.ledger.claim(
            current.call_record_id,
            expected_state_version=current.state_version,
            owner_id=self.worker_id,
            lease_expires_at=now + timedelta(seconds=self.policy.claim_lease_seconds),
            claimed_at=now,
        )
        if claimed is None:
            return False
        record = claimed
        if not await self.room_epochs.verify_active(
            record.conversation_id, record.room_epoch
        ):
            return await self._expire(record, now=now, code="room_epoch_gone")
        if (
            now > record.dispatch_snapshot.deadline_at
            and record.state not in _DEADLINE_EXEMPT_STATES
            and not self._awaits_acknowledged_task(record, now=now)
        ):
            return await self._expire(record, now=now, code="call_deadline_exceeded")
        receipt_checkpointed = await self._acceptance_checkpointed(record)
        record = await self._renew(record, now=now)
        if record is None:
            return False
        if record.state == "accepted":
            if receipt_checkpointed:
                released = await self._release(record, now=now)
                if released is not None:
                    try:
                        await self.recover_dispatch(released)
                    except (
                        RecoverableAdapterError,
                        RecoverableTransportError,
                        AmbiguousRemoteEffectError,
                        TimeoutError,
                    ):
                        await self._reschedule(
                            released,
                            now=now,
                            delay=record.runtime_policy.retry_backoff_initial_seconds,
                        )
            elif now - record.accepted_at >= timedelta(
                seconds=record.runtime_policy.orphan_acceptance_ttl_seconds
            ):
                return await self._expire(record, now=now, code="orphan_acceptance")
            else:
                # The checkpoint read before the claim saw it; this one does
                # not. Release it for the next cycle, at no time that would
                # refuse its owner.
                released = await self._release(record, now=now)
            return released is not None
        if record.state == "ready_to_dispatch":
            released = await self._release(
                record,
                now=now,
                delay=(
                    0
                    if receipt_checkpointed
                    else record.runtime_policy.retry_backoff_initial_seconds
                ),
            )
            if receipt_checkpointed and released is not None:
                try:
                    await self.recover_dispatch(released)
                except (
                    RecoverableAdapterError,
                    RecoverableTransportError,
                    AmbiguousRemoteEffectError,
                    TimeoutError,
                ):
                    await self._reschedule(
                        released,
                        now=now,
                        delay=record.runtime_policy.retry_backoff_initial_seconds,
                    )
            return released is not None
        if record.state == "dispatching":
            uncertain = transition_call(
                record,
                to_state="delivery_uncertain",
                updated_at=now,
                claim_owner=None,
                claim_expires_at=None,
                next_attempt_at=now,
            )
            winner, exact = await self._cas_or_load_winner(
                uncertain, expected_state_version=record.state_version
            )
            return exact or (winner is not None and winner.state != "dispatching")
        if record.state in {
            "cancel_pending",
            "continuation_pending",
            "input_required",
            "auth_required",
        }:
            return (
                await self._release(
                    record,
                    now=now,
                    delay=record.runtime_policy.retry_backoff_initial_seconds,
                )
                is not None
            )
        if record.state == "resuming" and record.continuation_command is not None:
            return (
                await self._release(
                    record,
                    now=now,
                    delay=record.runtime_policy.retry_backoff_initial_seconds,
                )
                is not None
            )
        # Continuation-owned delivery uncertainty is reconciled by the
        # continuation recovery phase, not dispatch inspect.
        if (
            record.state == "delivery_uncertain"
            and record.continuation_command is not None
        ):
            return (
                await self._release(
                    record,
                    now=now,
                    delay=record.runtime_policy.retry_backoff_initial_seconds,
                )
                is not None
            )
        if record.state not in {"delivery_uncertain", "working", "resuming"}:
            return (
                await self._release(
                    record,
                    now=now,
                    delay=record.runtime_policy.retry_backoff_initial_seconds,
                )
                is not None
            )

        command = dispatch_command(record)
        if await self._run_blocks_dispatch(record):
            await self._release(record, now=now)
            return False
        try:
            inspected = await self.dispatch.inspect(command)
        except AgentCardContractError:
            return await self._expire(record, now=now, code="agent_card_contract_error")
        except (
            RecoverableAdapterError,
            RecoverableTransportError,
            AmbiguousRemoteEffectError,
            TimeoutError,
        ):
            inspected = None
        record = await self._renew(record, now=datetime.now(UTC))
        if record is None:
            return False
        if inspected is not None and inspected.terminal_observation is not None:
            observation = inspected.terminal_observation
            _record_outcome, persisted_observation = await self.observations.record(
                observation
            )
            observation = persisted_observation.observation
            record = await self._renew(record, now=datetime.now(UTC))
            if record is None:
                return False
            terminal = apply_observation(
                record,
                observation,
                recent_limit=record.runtime_policy.recent_observation_id_limit,
            )
            winner, exact = await self._cas_or_load_winner(
                terminal, expected_state_version=record.state_version
            )
            return exact or (
                winner is not None and winner.state in TERMINAL_AGENT_CALL_STATES
            )
        if (
            inspected is not None
            and inspected.outcome == "interaction"
            and inspected.interaction_observation is not None
        ):
            observation = inspected.interaction_observation
            if unproven_re_ask(record, observation):
                # The replied question again, with no proof that the Agent
                # got the reply: a stale snapshot. Record nothing.
                return (
                    await self._release(
                        record,
                        now=now,
                        delay=record.runtime_policy.retry_backoff_initial_seconds,
                    )
                    is not None
                )
            if await repeats_superseded_question(record, observation, self.hitl):
                # The Agent asks again a question this call moved past: parked,
                # it would hang (#332). Fail the call instead.
                return await self._fail_repeated_question(record, observation, now=now)
            if observation.call_record_id is None:
                observation = observation.model_copy(
                    update={"call_record_id": record.call_record_id}
                )
            _record_outcome, persisted_observation = await self.observations.record(
                observation
            )
            observation = persisted_observation.observation
            record = await self._renew(record, now=datetime.now(UTC))
            if record is None:
                return False
            try:

                async def _cas(
                    candidate: AgentCallLedgerRecord, expected: int
                ) -> AgentCallLedgerRecord:
                    winner, _exact = await self._cas_or_load_winner(
                        candidate, expected_state_version=expected
                    )
                    if winner is None:
                        raise RecoverableCheckpointError(
                            "call recovery CAS winner unavailable"
                        )
                    return winner

                persisted, kind = await park_call_for_interaction(
                    call=record,
                    observation=observation,
                    hitl=self.hitl,
                    cas=_cas,
                )
            except RecoverableCheckpointError:
                return (
                    await self._release(
                        record,
                        now=now,
                        delay=record.runtime_policy.retry_backoff_initial_seconds,
                    )
                    is not None
                )
            if kind == "typed_waiting" and persisted.pending_interaction_id is not None:
                raw_spec = observation.interaction_spec
                if raw_spec is not None:
                    interaction = A2AInteractionSpec.model_validate(raw_spec)
                    fingerprint = sha256(
                        json.dumps(
                            interaction.model_dump(mode="json"),
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode()
                    ).hexdigest()
                    waiting_state = (
                        observation.event_kind
                        if observation.event_kind in {"input_required", "auth_required"}
                        else "input_required"
                    )
                    if (
                        persisted.state == waiting_state
                        and persisted.pending_interaction_id
                        == interaction.interaction_id
                        and persisted.interaction_fingerprint == fingerprint
                    ):
                        # A concurrent winner may have parked another round.
                        # Mark the exact matching observation applied, but do
                        # NOT publish the questionnaire here: model-first HITL
                        # presents the interaction to the kernel/model, which
                        # alone may escalate it to the user.
                        await self.observations.mark_ledger_applied(
                            observation.observation_id
                        )
            return persisted.state in {
                "input_required",
                "auth_required",
                *TERMINAL_AGENT_CALL_STATES,
            }
        if inspected is not None and inspected.outcome == "accepted":
            if record.state != "working":
                working = transition_call(
                    record,
                    to_state="working",
                    updated_at=now,
                    claim_owner=None,
                    claim_expires_at=None,
                    next_attempt_at=now
                    + timedelta(
                        seconds=record.runtime_policy.retry_backoff_max_seconds
                    ),
                )
                winner, exact = await self._cas_or_load_winner(
                    working, expected_state_version=record.state_version
                )
                return exact or (
                    winner is not None
                    and (
                        winner.state == "working"
                        or winner.state in TERMINAL_AGENT_CALL_STATES
                    )
                )
            else:
                # Healthy working polling has its own schedule and never consumes
                # delivery-uncertainty attempts.
                return (
                    await self._release(
                        record,
                        now=now,
                        delay=record.runtime_policy.retry_backoff_max_seconds,
                    )
                    is not None
                )
        if record.state == "working":
            if record.continuation_command is not None:
                return (
                    await self._release(
                        record,
                        now=now,
                        delay=record.runtime_policy.retry_backoff_initial_seconds,
                    )
                    is not None
                )
            return (
                await self._release(
                    record,
                    now=now,
                    delay=record.runtime_policy.retry_backoff_max_seconds,
                )
                is not None
            )
        attempts = record.inspection_attempts + 1
        if attempts >= record.runtime_policy.max_uncertain_inspection_attempts:
            return await self._expire(
                record, now=now, code="delivery_uncertainty_exhausted"
            )
        retry = record.model_copy(
            update={
                "inspection_attempts": attempts,
                "claim_owner": None,
                "claim_expires_at": None,
                "next_attempt_at": now
                + timedelta(seconds=_backoff(record.runtime_policy, attempts)),
                "state_version": record.state_version + 1,
                "updated_at": now,
            }
        )
        winner, exact = await self._cas_or_load_winner(
            retry, expected_state_version=record.state_version
        )
        return exact or (
            winner is not None
            and (
                winner.state in TERMINAL_AGENT_CALL_STATES
                or (
                    winner.state == retry.state
                    and winner.inspection_attempts >= retry.inspection_attempts
                )
            )
        )

    def _awaits_acknowledged_task(
        self, record: AgentCallLedgerRecord, *, now: datetime
    ) -> bool:
        """True while a remote task the Agent acknowledged may still finish.

        Such a call outlives the frozen Run deadline, including after a
        continuation, and keeps being polled until the wait ceiling.
        """
        waiting_since = record.accepted_at
        if record.client_replies:
            # A client reply restarts the wait: the question may have been
            # held for days before it.
            waiting_since = max(waiting_since, record.client_replies[-1].committed_at)
        return (
            record.state in {"working", "continuation_pending"}
            and record.a2a_task_id is not None
            and now - waiting_since <= self.call_wait_ceiling
        )

    async def _close_if_run_ended(self, record: AgentCallLedgerRecord) -> bool:
        """Close an open call whose Run has already ended for good.

        A terminal Run never resumes, so the call has nothing left to answer.
        Left open it would stay due forever and fill the recovery batch.
        """
        if self.cancellation is None or self.run_store is None:
            return False
        run = await self.run_store.load(record.run_id)
        if run is None or run.status not in TERMINAL_RUN_STATUSES:
            return False
        try:
            state = await self.cancellation.close_call_of_ended_run(
                record.call_record_id, reason="run_ended"
            )
        except KeyError:
            # Room deletion removed the call meanwhile; nothing is left to close.
            logger.emit(
                E.A2A_CALL_CLOSED_FOR_ENDED_RUN,
                call_record_id=record.call_record_id,
                run_id=record.run_id,
                run_status=run.status,
                call_state="deleted",
            )
            return False
        # ``call_state`` is the call's terminal state now; a concurrent
        # winner, such as the Agent's own result, may have closed it first.
        logger.emit(
            E.A2A_CALL_CLOSED_FOR_ENDED_RUN,
            call_record_id=record.call_record_id,
            run_id=record.run_id,
            run_status=run.status,
            call_state=state,
        )
        return True

    async def _run_blocks_dispatch(self, record: AgentCallLedgerRecord) -> bool:
        if self.run_store is None:
            return False
        run = await self.run_store.load(record.run_id)
        return run is None or run.status in {"canceling", *TERMINAL_RUN_STATUSES}

    async def _expire(
        self, record: AgentCallLedgerRecord, *, now: datetime, code: str
    ) -> bool:
        observation = NormalizedA2AObservation(
            observation_id=f"recovery-expiry-{record.call_record_id}-{code}",
            call_record_id=record.call_record_id,
            source_kind="inspection",
            source_identity=f"recovery:{record.call_record_id}:{code}",
            binding_scope=record.endpoint_scope_digest,
            event_kind="terminal",
            observed_at=now,
            task_id=record.a2a_task_id,
            context_id=record.a2a_context_id,
            status="expired",
            content=[TextPart(text="The Agent call expired during recovery.")],
            error_code=code,
            error_message=code.replace("_", " "),
        )
        await self.observations.record(observation)
        renewed = await self._renew(record, now=datetime.now(UTC))
        if renewed is None:
            return False
        expired = apply_observation(
            renewed,
            observation,
            recent_limit=renewed.runtime_policy.recent_observation_id_limit,
        )
        winner, exact = await self._cas_or_load_winner(
            expired, expected_state_version=renewed.state_version
        )
        return exact or (
            winner is not None and winner.state in TERMINAL_AGENT_CALL_STATES
        )

    async def _fail_repeated_question(
        self,
        record: AgentCallLedgerRecord,
        observation: NormalizedA2AObservation,
        *,
        now: datetime,
    ) -> bool:
        """Fail the claimed call for a repeated superseded question."""
        fenced_calls: list[AgentCallLedgerRecord] = []

        async def fence(
            current: AgentCallLedgerRecord,
        ) -> AgentCallLedgerRecord | None:
            renewed = await self._renew(current, now=datetime.now(UTC))
            if renewed is None:
                return None
            fenced_calls.append(renewed)
            if not await self.room_epochs.verify_active(
                renewed.conversation_id, renewed.room_epoch
            ):
                # The next pass expires the call for its room.
                return None
            return renewed

        async def cas(
            candidate: AgentCallLedgerRecord, expected: int
        ) -> AgentCallLedgerRecord:
            winner, _exact = await self._cas_or_load_winner(
                candidate, expected_state_version=expected
            )
            if winner is None:
                raise RecoverableCheckpointError("call recovery CAS winner unavailable")
            return winner

        try:
            outcome, persisted = await fail_repeated_question(
                record,
                observation,
                observations=self.observations,
                fence=fence,
                cas=cas,
            )
        except RecoverableCheckpointError as exc:
            logger.emit(
                E.A2A_QUESTION_REPEATED_FAILURE_DEFERRED,
                call_record_id=log_id(record.call_record_id),
                error_type=type(exc).__name__,
            )
            persisted, outcome = None, "refused"
        if outcome == "fence_failed":
            return False
        if outcome == "refused" or persisted is None:
            held = fenced_calls[-1] if fenced_calls else record
            return (
                await self._release(
                    held,
                    now=now,
                    delay=held.runtime_policy.retry_backoff_initial_seconds,
                )
                is not None
            )
        return persisted.state in TERMINAL_AGENT_CALL_STATES

    async def _cas_or_load_winner(
        self,
        candidate: AgentCallLedgerRecord,
        *,
        expected_state_version: int,
    ) -> tuple[AgentCallLedgerRecord | None, bool]:
        try:
            outcome = await self.ledger.cas(
                candidate, expected_state_version=expected_state_version
            )
            if outcome in {"accepted", "replayed"}:
                return candidate, True
            winner = await self.ledger.load_by_record_id(candidate.call_record_id)
        except RecoverableAdapterError:
            return None, False
        if winner is None:
            return None, False
        return winner, winner == candidate

    async def _renew(
        self, record: AgentCallLedgerRecord, *, now: datetime
    ) -> AgentCallLedgerRecord | None:
        lease_base = max(record.claim_expires_at or now, now)
        return await self.ledger.renew(
            record.call_record_id,
            expected_state_version=record.state_version,
            owner_id=self.worker_id,
            lease_expires_at=lease_base
            + timedelta(seconds=self.policy.claim_lease_seconds),
            renewed_at=now,
        )

    async def _acceptance_checkpointed(self, record: AgentCallLedgerRecord) -> bool:
        return await self.checkpoints.is_acceptance_checkpointed(
            record.run_id,
            record.invocation_id,
            record.acceptance_id,
            record.idempotency_key,
            record.binding_digest,
        )

    async def _release(
        self, record: AgentCallLedgerRecord, *, now: datetime, delay: int = 0
    ) -> AgentCallLedgerRecord | None:
        return await self._release_at(
            record,
            now=now,
            next_attempt_at=now + timedelta(seconds=delay),
        )

    async def _release_at(
        self,
        record: AgentCallLedgerRecord,
        *,
        now: datetime,
        next_attempt_at: datetime,
    ) -> AgentCallLedgerRecord | None:
        return await self.ledger.release(
            record.call_record_id,
            expected_state_version=record.state_version,
            owner_id=self.worker_id,
            next_attempt_at=next_attempt_at,
            released_at=now,
        )

    async def _reschedule(
        self,
        record: AgentCallLedgerRecord,
        *,
        now: datetime,
        delay: int,
    ) -> bool:
        scheduled = record.model_copy(
            update={
                "next_attempt_at": now + timedelta(seconds=delay),
                "state_version": record.state_version + 1,
                "updated_at": now,
            }
        )
        winner, exact = await self._cas_or_load_winner(
            scheduled, expected_state_version=record.state_version
        )
        return exact or (
            winner is not None
            and winner.next_attempt_at is not None
            and winner.next_attempt_at > now
        )


class A2AInboxRecoveryService:
    def __init__(
        self,
        *,
        processor: A2AObservationProcessor,
        inbox: ObservationInboxStore,
        policy: A2ARuntimePolicy | None = None,
    ) -> None:
        self.processor = processor
        self.inbox = inbox
        self.policy = policy or A2ARuntimePolicy()

    async def recover_due(self, *, due_at: datetime) -> int:
        records = await self.inbox.list_due(
            due_at=due_at, limit=self.policy.recovery_batch_limit
        )
        completed = 0
        for record in records:
            claim_token = uuid4().hex
            try:
                outcome = await self.processor.process(
                    record.observation_id, claim_token=claim_token
                )
            except KernelConflict:
                await self.processor.defer_poison(
                    record.observation_id,
                    claim_token=claim_token,
                    error=_kernel_conflict_marker(),
                    now=due_at,
                )
                continue
            except ValueError as exc:
                await self.processor.defer_poison(
                    record.observation_id,
                    claim_token=claim_token,
                    error=type(exc).__name__,
                    now=due_at,
                )
                continue
            if outcome in {"retryable", "conflict"}:
                continue
            try:
                current = await self.inbox.load(record.observation_id)
            except RecoverableAdapterError:
                continue
            if _inbox_recovery_progressed(record, current):
                completed += 1
        return completed


class A2AContinuationRecoveryService:
    def __init__(
        self, coordinator: A2AContinuationCoordinator, ledger: AgentCallLedgerStore
    ):
        self.coordinator = coordinator
        self.ledger = ledger

    async def recover_due(self, *, due_at: datetime, limit: int = 100) -> int:
        recovered = 0
        for call in await self.ledger.list_due(due_at=due_at, limit=limit):
            if call.state in {"input_required", "auth_required"}:
                await self.coordinator.reconcile_answer(
                    call_record_id=call.call_record_id
                )
                try:
                    current = await self.ledger.load_by_record_id(call.call_record_id)
                except RecoverableAdapterError:
                    continue
                if _call_recovery_progressed(call, current):
                    recovered += 1
                continue
            if call.continuation_command is None or call.state not in {
                "resuming",
                "delivery_uncertain",
                "working",
            }:
                continue
            if call.state == "working" and call.continuation_state != "accepted":
                continue
            await self.coordinator.recover_call(call_record_id=call.call_record_id)
            try:
                current = await self.ledger.load_by_record_id(call.call_record_id)
            except RecoverableAdapterError:
                continue
            if _call_recovery_progressed(call, current):
                recovered += 1
        return recovered


class A2ACancellationRecoveryService:
    def __init__(
        self, coordinator: A2ACancellationCoordinator, ledger: AgentCallLedgerStore
    ):
        self.coordinator = coordinator
        self.ledger = ledger

    async def recover_due(self, *, due_at: datetime, limit: int = 100) -> int:
        recovered = 0
        for call in await self.ledger.list_due(due_at=due_at, limit=limit):
            if call.state != "cancel_pending" or call.cancellation_command is None:
                continue
            await self.coordinator.recover_call(call_record_id=call.call_record_id)
            try:
                current = await self.ledger.load_by_record_id(call.call_record_id)
            except RecoverableAdapterError:
                continue
            if _call_recovery_progressed(call, current):
                recovered += 1
        return recovered


class A2AArtifactRecoveryService:
    """Artifact checkpoints are recovered by replaying artifact inbox rows."""

    def __init__(self, inbox_recovery: A2AInboxRecoveryService) -> None:
        self.inbox_recovery = inbox_recovery

    async def recover_due(self, *, due_at: datetime) -> int:
        return await self.inbox_recovery.recover_due(due_at=due_at)


class A2ARecoveryCycle:
    """Explicit recovery ordering; callers supply unbound phase functions."""

    def __init__(
        self,
        *,
        cancellation: RecoverPhase,
        continuation: RecoverPhase,
        observations: RecoverPhase,
        calls: RecoverPhase,
        artifacts: RecoverPhase,
        generic_runs: RecoverPhase,
        projection: RecoverPhase,
        watchdog: RecoverPhase,
    ) -> None:
        self.phases = (
            ("cancellation", cancellation),
            ("continuation", continuation),
            ("observations", observations),
            ("calls", calls),
            ("artifacts", artifacts),
            ("generic_runs", generic_runs),
            ("projection", projection),
            ("watchdog", watchdog),
        )
        # Failed phase names of the last finished cycle; None before the first.
        self.last_failed_phases: list[str] | None = None

    async def run_once(self) -> None:
        """Run phases in order, isolating one phase failure from the rest.

        Cancellation is still propagated so job shutdown remains responsive; any
        other phase exception is logged and the cycle continues to the next
        phase. Watchdog remains the last phase by construction.

        ``recovery_cycle_completed`` is INFO (WARNING with failed phases) when
        the set of failed phases changed since the last cycle, else DEBUG.
        """
        started = time.perf_counter()
        failed: list[str] = []
        for name, phase in self.phases:
            try:
                await phase()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed.append(name)
                logger.emit(E.A2A_RECOVERY_PHASE_FAILED, exc=exc, phase=name)
        if failed == self.last_failed_phases:
            level = logging.DEBUG
        else:
            level = logging.WARNING if failed else logging.INFO
        self.last_failed_phases = failed
        logger.emit(
            E.RECOVERY_CYCLE_COMPLETED,
            level=level,
            failed_phases=failed,
            phase_count=len(self.phases),
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )


def _kernel_conflict_marker() -> str:
    fingerprint = sha256(b"observation-sink:KernelConflict").hexdigest()[:16]
    return f"KernelConflict:{fingerprint}"


def _general_call_recovery_progressed(
    before: AgentCallLedgerRecord,
    current: AgentCallLedgerRecord | None,
    *,
    due_at: datetime,
) -> bool:
    if current is None:
        return False
    if any(
        (
            current.state != before.state,
            current.inspection_attempts != before.inspection_attempts,
            current.transport_attempts != before.transport_attempts,
            current.continuation_attempts != before.continuation_attempts,
            current.cancellation_attempts != before.cancellation_attempts,
            current.terminal_result_digest != before.terminal_result_digest,
            current.error_code != before.error_code,
        )
    ):
        return True
    return (
        current.next_attempt_at is not None
        and current.next_attempt_at > due_at
        and current.next_attempt_at != before.next_attempt_at
    )


def _inbox_recovery_progressed(
    before: A2AObservationInboxRecord,
    current: A2AObservationInboxRecord | None,
) -> bool:
    if current is None:
        return False
    return (
        current.state_version > before.state_version
        and current.state not in {"pending", "claimed"}
        and (
            current.state != before.state
            or current.delivery_state != before.delivery_state
            or current.outcome_digest != before.outcome_digest
        )
    )


def _call_recovery_progressed(
    before: AgentCallLedgerRecord,
    current: AgentCallLedgerRecord | None,
) -> bool:
    if current is None or current.state_version <= before.state_version:
        return False
    return any(
        (
            current.state != before.state,
            current.answer_applied != before.answer_applied,
            current.continuation_state != before.continuation_state,
            current.continuation_attempts != before.continuation_attempts,
            current.cancellation_state != before.cancellation_state,
            current.cancellation_attempts != before.cancellation_attempts,
            current.inspection_attempts != before.inspection_attempts,
            current.terminal_result_digest != before.terminal_result_digest,
        )
    )


def dispatch_command(
    record: AgentCallLedgerRecord,
    *,
    materialized_resources: list[MaterializedResourcePart] | None = None,
) -> A2ADispatchCommand:
    return A2ADispatchCommand(
        command_id=record.dispatch_snapshot.command_id,
        call_record_id=record.call_record_id,
        invocation_id=record.invocation_id,
        message_id=record.dispatch_snapshot.message_id,
        binding_id=record.binding_id,
        agent_id=record.agent_id,
        skill_id=record.skill_id,
        endpoint_scope=record.dispatch_snapshot.endpoint_scope,
        transport_kind=record.transport_kind,
        direct_mode=record.dispatch_snapshot.direct_mode,
        task=record.dispatch_snapshot.task,
        materialized_resources=list(materialized_resources or []),
        conversation_id=record.conversation_id,
        room_epoch=record.room_epoch,
        deadline_at=record.dispatch_snapshot.deadline_at,
        observation_cursor=_reply_cursor(record),
    )


def _reply_cursor(record: AgentCallLedgerRecord) -> str | None:
    """A held client reply's command id: every observation then carries it."""
    command = record.continuation_command
    if command is None or command.reply_id is None:
        return None
    return command.command_id


def _backoff(policy: A2ARuntimePolicy, attempts: int) -> int:
    return min(
        policy.retry_backoff_initial_seconds * (2 ** max(attempts - 1, 0)),
        policy.retry_backoff_max_seconds,
    )
