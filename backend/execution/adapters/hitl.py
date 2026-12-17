"""Durable HITL application port for the orchestrator runtime.

The orchestrator's ``HITLApplicationPort`` (see
``execution/orchestrator/a2a_runtime/ports.py``) persists typed A2A interactions
(``A2AInteractionSpec`` + ``HITLRouteSnapshotV2``) and their durable answer
records. This module provides:

* ``HITLApplicationStore`` — the durable store contract;
* ``DurableHITLApplicationPort`` — the production adapter that mirrors the
  semantics of the in-memory test double exactly (route fingerprint,
  authenticated answerer, verified auth references, answer idempotency).

The Mongo-backed store lives in ``execution/repository/orchestrator/hitl.py`` so step 5b only has
to construct and inject it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Protocol

from common.dto.hitl import (
    A2AInteractionSpec,
    ClientQuestion,
    ClientQuestionItem,
    HITLQuestionAnswer,
)
from execution.orchestrator.a2a_runtime.models import (
    AgentCallLedgerRecord,
    DurableHITLAnswerRecord,
    HITLRouteSnapshotV2,
    VerifiedAuthReferenceBinding,
)
from execution.orchestrator.a2a_runtime.ports import HITLAbandonment


class HITLApplicationStore(Protocol):
    async def ensure_interaction(
        self,
        *,
        interaction_id: str,
        spec: A2AInteractionSpec,
        route: HITLRouteSnapshotV2,
        fingerprint: str,
    ) -> str: ...

    async def load_interaction(
        self, interaction_id: str
    ) -> StoredHITLInteraction | None: ...

    async def get_eligible_interactions(
        self, conversation_id: str
    ) -> list[StoredHITLInteraction]: ...

    async def get_published_interactions(
        self, conversation_id: str
    ) -> list[StoredHITLInteraction]: ...

    async def list_by_run_ids(
        self, run_ids: list[str]
    ) -> list[StoredHITLInteraction]: ...

    async def mark_eligible(self, interaction_id: str) -> str: ...

    async def mark_published(self, interaction_id: str) -> str: ...

    async def abandon(
        self, interaction_id: str, *, call_record_id: str, reason: str
    ) -> str: ...

    async def load_answer(
        self, interaction_id: str, interaction_revision: int
    ) -> DurableHITLAnswerRecord | None: ...

    async def ensure_answer(
        self,
        *,
        interaction_id: str,
        interaction_revision: int,
        record: DurableHITLAnswerRecord,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class StoredHITLInteraction:
    interaction_id: str
    spec: A2AInteractionSpec
    route: HITLRouteSnapshotV2
    fingerprint: str
    eligible: bool
    abandoned: tuple[str, str] | None = None
    published: bool = False


class DurableHITLApplicationPort:
    def __init__(self, *, hitl_store: HITLApplicationStore) -> None:
        self._hitl_store = hitl_store

    async def create_or_replay(
        self,
        *,
        call: AgentCallLedgerRecord,
        interaction: A2AInteractionSpec,
        interaction_fingerprint: str,
    ) -> str:
        route = HITLRouteSnapshotV2(
            orchestration_run_id=call.run_id,
            call_record_id=call.call_record_id,
            invocation_id=call.invocation_id,
            conversation_id=call.conversation_id,
            room_epoch=call.room_epoch,
            binding_id=call.binding_id,
            agent_id=call.agent_id,
            task_id=call.a2a_task_id,
            context_id=call.a2a_context_id,
            interaction_revision=1,
            interaction_fingerprint=interaction_fingerprint,
        )
        interaction_id = interaction.interaction_id
        outcome = await self._hitl_store.ensure_interaction(
            interaction_id=interaction_id,
            spec=interaction,
            route=route,
            fingerprint=interaction_fingerprint,
        )
        if outcome == "conflict":
            raise ValueError("HITL interaction identity conflict")
        if (
            call.state in {"input_required", "auth_required"}
            and call.pending_interaction_id == interaction_id
            and call.interaction_fingerprint == interaction_fingerprint
        ):
            await self._hitl_store.mark_eligible(interaction_id)
        return interaction_id

    async def activate(
        self,
        interaction_id: str,
        *,
        call_record_id: str,
        interaction_fingerprint: str,
    ) -> str:
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None:
            return "error"
        if (
            stored.route.call_record_id != call_record_id
            or stored.fingerprint != interaction_fingerprint
            or stored.abandoned is not None
        ):
            return "conflict"
        return await self._hitl_store.mark_eligible(interaction_id)

    async def get_eligible_interactions(
        self, conversation_id: str
    ) -> list[tuple[A2AInteractionSpec, HITLRouteSnapshotV2, str]]:
        docs = await self._hitl_store.get_eligible_interactions(conversation_id)
        return [
            (
                A2AInteractionSpec.model_validate(doc.spec.model_dump(mode="python")),
                HITLRouteSnapshotV2.model_validate(doc.route.model_dump(mode="python")),
                doc.fingerprint,
            )
            for doc in docs
        ]

    async def get_published_interactions(
        self, conversation_id: str
    ) -> list[tuple[A2AInteractionSpec, HITLRouteSnapshotV2, str]]:
        docs = await self._hitl_store.get_published_interactions(conversation_id)
        actionable: list[StoredHITLInteraction] = []
        for doc in docs:
            answer = await self._hitl_store.load_answer(
                doc.interaction_id, doc.route.interaction_revision
            )
            if answer is None:
                actionable.append(doc)
        return [
            (
                A2AInteractionSpec.model_validate(doc.spec.model_dump(mode="python")),
                HITLRouteSnapshotV2.model_validate(doc.route.model_dump(mode="python")),
                doc.fingerprint,
            )
            for doc in actionable
        ]

    async def list_by_run_ids(
        self, run_ids: list[str], user_message_ids: Mapping[str, str]
    ) -> list[ClientQuestion]:
        """Every interaction of the given Runs, newest first by store order.

        Abandoned and ineligible interactions are included: the Session decides
        which it shows. The read is bounded by its caller's run ids. The
        caller supplies each Run's user message id, so a Question carries the
        id of the Step that asked it.
        """
        if not run_ids:
            return []
        stored = await self._hitl_store.list_by_run_ids(run_ids)
        questions: list[ClientQuestion] = []
        for row in stored:
            run_id = row.route.orchestration_run_id
            user_message_id = user_message_ids.get(run_id) if run_id else None
            if not user_message_id:
                continue
            questions.append(
                ClientQuestion(
                    interaction_id=row.interaction_id,
                    interaction_revision=row.route.interaction_revision,
                    call_record_id=row.route.call_record_id,
                    member_kinds=[
                        question.interaction_kind.value
                        for question in row.spec.questions
                    ],
                    items=[
                        ClientQuestionItem(
                            item_id=question.question_id,
                            label=question.header,
                            text=question.prompt,
                            answer_kind=question.answer_kind,
                            choices=list(question.choices)
                            if question.choices is not None
                            else None,
                            choice_options=list(question.choice_options)
                            if question.choice_options is not None
                            else None,
                            allow_other=question.allow_other,
                            required=question.required,
                        )
                        for question in row.spec.questions
                    ],
                    run_id=run_id or "",
                    user_message_id=user_message_id,
                    held=False,
                    published=row.published,
                    abandoned=row.abandoned is not None,
                )
            )
        return questions

    async def is_published(self, interaction_id: str) -> bool:
        """The stored published flag, also for abandoned or ineligible rows."""
        stored = await self._hitl_store.load_interaction(interaction_id)
        return stored is not None and stored.published

    async def abandonment(self, interaction_id: str) -> HITLAbandonment | None:
        """The abandoned row's call, fingerprint and reason; None otherwise.

        None for a missing row and for a row that is not abandoned, including
        one created but never activated.
        """
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None or stored.abandoned is None:
            return None
        return HITLAbandonment(
            call_record_id=stored.route.call_record_id,
            fingerprint=stored.fingerprint,
            reason=stored.abandoned[1],
        )

    async def publish(self, interaction_id: str, *, call_record_id: str) -> str:
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None:
            return "error"
        if stored.route.call_record_id != call_record_id:
            return "conflict"
        return await self._hitl_store.mark_published(interaction_id)

    async def abandon(
        self,
        interaction_id: str,
        *,
        call_record_id: str,
        reason: str,
    ) -> str:
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None:
            return "absent"
        if stored.route.call_record_id != call_record_id:
            return "conflict"
        return await self._hitl_store.abandon(
            interaction_id, call_record_id=call_record_id, reason=reason
        )

    async def read_interaction(
        self, interaction_id: str
    ) -> tuple[A2AInteractionSpec, HITLRouteSnapshotV2, str] | None:
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None or not stored.eligible or stored.abandoned is not None:
            return None
        return _clone_spec(stored.spec), _clone_route(stored.route), stored.fingerprint

    async def read_stored_interaction(
        self, interaction_id: str
    ) -> tuple[A2AInteractionSpec, HITLRouteSnapshotV2, str] | None:
        """The stored interaction even when abandoned or ineligible.

        A repeat pass on still needs its route after the Run ends (Q12).
        """
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None:
            return None
        return _clone_spec(stored.spec), _clone_route(stored.route), stored.fingerprint

    async def read_answers(
        self, interaction_id: str, interaction_revision: int
    ) -> list[HITLQuestionAnswer] | None:
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None or not stored.eligible or stored.abandoned is not None:
            return None
        record = await self._hitl_store.load_answer(
            interaction_id, interaction_revision
        )
        return list(record.answers) if record is not None else None

    async def read_answer_record(
        self, interaction_id: str, interaction_revision: int
    ) -> DurableHITLAnswerRecord | None:
        return await self._hitl_store.load_answer(interaction_id, interaction_revision)

    async def answer(
        self,
        *,
        interaction_id: str,
        interaction_revision: int,
        route_fingerprint: str,
        answers: list[HITLQuestionAnswer],
        authenticated_answerer_id: str,
        verified_auth_reference_digests: list[str],
        verified_auth_references: list[VerifiedAuthReferenceBinding],
        answered_by_client_id: str | None = None,
        answered_by_person: bool = False,
    ) -> str:
        stored = await self._hitl_store.load_interaction(interaction_id)
        if stored is None or not stored.eligible or stored.abandoned is not None:
            raise KeyError(interaction_id)
        if (
            stored.route.interaction_revision != interaction_revision
            or stored.route.fingerprint != route_fingerprint
        ):
            raise ValueError("HITL route fingerprint or revision changed")
        stored.spec.validate_answers(answers)
        answer_digest = _digest_json(
            [answer.model_dump(mode="json") for answer in answers]
        )
        record = DurableHITLAnswerRecord(
            interaction_id=interaction_id,
            interaction_revision=interaction_revision,
            route_fingerprint=route_fingerprint,
            authenticated_answerer_id=authenticated_answerer_id,
            answered_by_client_id=answered_by_client_id,
            answered_by_person=answered_by_person,
            answer_digest=answer_digest,
            answers=answers,
            verified_auth_reference_digests=verified_auth_reference_digests,
            verified_auth_references=verified_auth_references,
            applied_at=datetime.now(UTC),
        )
        outcome = await self._hitl_store.ensure_answer(
            interaction_id=interaction_id,
            interaction_revision=interaction_revision,
            record=record,
        )
        if outcome == "conflict":
            raise ValueError("HITL answer identity conflict")
        return answer_digest


def _clone_spec(spec: A2AInteractionSpec) -> A2AInteractionSpec:
    return A2AInteractionSpec.model_validate(spec.model_dump(mode="python"))


def _clone_route(route: HITLRouteSnapshotV2) -> HITLRouteSnapshotV2:
    return HITLRouteSnapshotV2.model_validate(route.model_dump(mode="python"))


def _answer_identity(record: DurableHITLAnswerRecord) -> tuple[object, ...]:
    return (
        record.interaction_id,
        record.interaction_revision,
        record.route_fingerprint,
        record.authenticated_answerer_id,
        record.answered_by_client_id,
        record.answered_by_person,
        record.answer_digest,
        tuple(record.answers),
        tuple(record.verified_auth_reference_digests),
        tuple(record.verified_auth_references),
    )


def answers_identical(
    first: DurableHITLAnswerRecord, second: DurableHITLAnswerRecord
) -> bool:
    """Compare answer identity, ignoring the per-attempt ``applied_at``."""
    return _answer_identity(first) == _answer_identity(second)


class HITLMessageCancellationAdapter:
    """Cancel the open HITL requests of a user message after its Run is claimed."""

    def __init__(self, hitl_manager) -> None:
        self._hitl_manager = hitl_manager

    async def cancel_requests_for_message(self, message_id: str) -> None:
        await self._hitl_manager.cancel_requests_for_message(message_id)


def _digest_json(value: object) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return sha256(canonical.encode()).hexdigest()


__all__ = [
    "DurableHITLApplicationPort",
    "HITLApplicationStore",
    "HITLMessageCancellationAdapter",
    "StoredHITLInteraction",
    "answers_identical",
]
