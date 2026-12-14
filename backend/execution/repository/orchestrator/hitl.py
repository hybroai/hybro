"""Mongo-backed durable HITL application store for the orchestrator runtime.

Collection: ``orchestrator_hitl_interactions``. Index provisioning is owned by
``execution/orchestrator/a2a_runtime/persistence.py`` (consumed by
``execution.repository.orchestrator.indexes.ensure_orchestrator_indexes``);
constructing and injecting this store is
deferred to step 5b (container wiring).
"""

from __future__ import annotations

from typing import Any

from pymongo.errors import DuplicateKeyError

from common.dto.hitl import A2AInteractionSpec
from execution.adapters.hitl import StoredHITLInteraction, answers_identical
from execution.orchestrator.a2a_runtime.models import (
    DurableHITLAnswerRecord,
    HITLRouteSnapshotV2,
)
from execution.orchestrator.a2a_runtime.persistence import (
    HITL_INTERACTIONS_COLLECTION,
)
from execution.repository.orchestrator.stores import (
    _mongo_await,
    _restore_utc_datetimes,
)


class MongoHITLApplicationStore:
    def __init__(self, collection: Any) -> None:
        self._collection = collection

    async def ensure_interaction(
        self,
        *,
        interaction_id: str,
        spec: A2AInteractionSpec,
        route: HITLRouteSnapshotV2,
        fingerprint: str,
    ) -> str:
        existing = await self._collection.find_one({"interaction_id": interaction_id})
        if existing is not None:
            return (
                "replayed"
                if _same_interaction(existing, spec, route, fingerprint)
                else "conflict"
            )
        doc = {
            "interaction_id": interaction_id,
            "spec": spec.model_dump(mode="python"),
            "route": route.model_dump(mode="python"),
            "fingerprint": fingerprint,
            "eligible": False,
            "abandoned": None,
            "published": False,
            "answers": {},
        }
        try:
            await self._collection.insert_one(doc)
        except DuplicateKeyError:
            winner = await self._collection.find_one({"interaction_id": interaction_id})
            if winner is None:
                raise
            return (
                "replayed"
                if _same_interaction(winner, spec, route, fingerprint)
                else "conflict"
            )
        return "accepted"

    async def delete_by_epoch(self, conversation_id: str, room_epoch: int) -> int:
        """Delete the room epoch's questions and answers, for room deletion."""
        result = await self._collection.delete_many(
            {"route.room_id": conversation_id, "route.room_epoch": room_epoch}
        )
        return int(getattr(result, "deleted_count", 0) or 0)

    async def load_interaction(
        self, interaction_id: str
    ) -> StoredHITLInteraction | None:
        # A transient error is retriable for every caller (#332 plan 4.3).
        doc = await _mongo_await(
            self._collection.find_one({"interaction_id": interaction_id})
        )
        if doc is None:
            return None
        return _interaction_from_doc(doc)

    async def get_eligible_interactions(
        self, conversation_id: str
    ) -> list[StoredHITLInteraction]:
        cursor = self._collection.find(
            {"route.room_id": conversation_id, "eligible": True, "abandoned": None}
        )
        return [_interaction_from_doc(doc) for doc in await cursor.to_list(None)]

    async def get_published_interactions(
        self, conversation_id: str
    ) -> list[StoredHITLInteraction]:
        cursor = self._collection.find(
            {
                "route.room_id": conversation_id,
                "eligible": True,
                "abandoned": None,
                "published": True,
            }
        )
        docs = await cursor.to_list(None)
        return [
            _interaction_from_doc(doc)
            for doc in docs
            if str((doc.get("route") or {}).get("interaction_revision") or 1)
            not in (doc.get("answers") or {})
        ]

    async def list_by_run_ids(self, run_ids: list[str]) -> list[StoredHITLInteraction]:
        """The interactions of these Runs, newest first, bounded per Run."""
        if not run_ids:
            return []
        documents: list[dict] = []
        for run_id in run_ids:
            cursor = self._collection.find(
                {"route.orchestration_run_id": run_id},
                sort=[("_id", -1)],
                limit=100,
            )
            documents.extend(await cursor.to_list(None))
        documents.sort(key=lambda doc: doc.get("_id"), reverse=True)
        return [_interaction_from_doc(doc) for doc in documents]

    async def mark_eligible(self, interaction_id: str) -> str:
        doc = await self._collection.find_one({"interaction_id": interaction_id})
        if doc is None:
            return "error"
        if doc.get("eligible"):
            return "replayed"
        result = await self._collection.update_one(
            {"interaction_id": interaction_id, "eligible": False},
            {"$set": {"eligible": True}},
        )
        if _changed(result):
            return "accepted"
        winner = await self._collection.find_one({"interaction_id": interaction_id})
        if winner is None:
            return "error"
        return "replayed" if winner.get("eligible") else "conflict"

    async def mark_published(self, interaction_id: str) -> str:
        doc = await self._collection.find_one({"interaction_id": interaction_id})
        if doc is None:
            return "error"
        if doc["published"]:
            return "replayed"
        result = await self._collection.update_one(
            {"interaction_id": interaction_id, "published": False},
            {"$set": {"published": True}},
        )
        if _changed(result):
            return "accepted"
        winner = await self._collection.find_one({"interaction_id": interaction_id})
        if winner is None:
            return "error"
        return "replayed" if winner["published"] else "conflict"

    async def abandon(
        self, interaction_id: str, *, call_record_id: str, reason: str
    ) -> str:
        doc = await self._collection.find_one({"interaction_id": interaction_id})
        if doc is None:
            return "absent"
        abandoned = doc.get("abandoned")
        if abandoned:
            return (
                "replayed"
                if abandoned.get("call_record_id") == call_record_id
                else "conflict"
            )
        route = doc.get("route") or {}
        interaction_revision = int(route.get("interaction_revision") or 1)
        lifecycle_close = reason.startswith("terminal_winner:") or (
            reason == "superseded_by_new_interaction"
        )
        if (
            route.get("call_record_id") != call_record_id
            or (not lifecycle_close and not doc.get("eligible"))
            or (
                not lifecycle_close
                and str(interaction_revision) in (doc.get("answers") or {})
            )
        ):
            return "conflict"
        fence = {
            "interaction_id": interaction_id,
            "route.call_record_id": call_record_id,
            "route.interaction_revision": interaction_revision,
            "abandoned": None,
        }
        if not lifecycle_close:
            fence["eligible"] = True
            fence[f"answers.{interaction_revision}"] = {"$exists": False}
        result = await self._collection.update_one(
            fence,
            {
                "$set": {
                    "abandoned": {"call_record_id": call_record_id, "reason": reason},
                    "eligible": False,
                }
            },
        )
        if _changed(result):
            return "accepted"
        winner = await self._collection.find_one({"interaction_id": interaction_id})
        if winner is None:
            return "absent"
        winner_abandoned = winner.get("abandoned")
        if not winner_abandoned:
            return "conflict"
        return (
            "replayed"
            if winner_abandoned.get("call_record_id") == call_record_id
            else "conflict"
        )

    async def load_answer(
        self, interaction_id: str, interaction_revision: int
    ) -> DurableHITLAnswerRecord | None:
        doc = await self._collection.find_one({"interaction_id": interaction_id})
        if doc is None:
            return None
        answers = doc.get("answers") or {}
        raw = answers.get(str(interaction_revision))
        if raw is None:
            return None
        # Mongo returns naive datetimes; the answer marker on the call ledger is
        # compared with this record, so restore UTC like the ledger does.
        return DurableHITLAnswerRecord.model_validate(_restore_utc_datetimes(raw))

    async def ensure_answer(
        self,
        *,
        interaction_id: str,
        interaction_revision: int,
        record: DurableHITLAnswerRecord,
    ) -> str:
        doc = await self._collection.find_one({"interaction_id": interaction_id})
        if doc is None:
            return "conflict"
        stored = _interaction_from_doc(doc)
        if (
            not stored.eligible
            or stored.abandoned is not None
            or stored.route.interaction_revision != interaction_revision
            or record.interaction_id != interaction_id
            or record.interaction_revision != interaction_revision
            or record.route_fingerprint != stored.route.fingerprint
        ):
            return "conflict"
        existing = await self.load_answer(interaction_id, interaction_revision)
        if existing is not None:
            return "replayed" if answers_identical(existing, record) else "conflict"
        result = await self._collection.update_one(
            {
                "interaction_id": interaction_id,
                "eligible": True,
                "abandoned": None,
                "route.interaction_revision": interaction_revision,
                f"answers.{interaction_revision}": {"$exists": False},
            },
            {
                "$set": {
                    f"answers.{interaction_revision}": record.model_dump(mode="python")
                }
            },
        )
        if getattr(result, "matched_count", 0):
            return "accepted"
        winner = await self.load_answer(interaction_id, interaction_revision)
        if winner is None:
            return "conflict"
        return "replayed" if answers_identical(winner, record) else "conflict"


def _same_interaction(
    doc: dict[str, Any],
    spec: A2AInteractionSpec,
    route: HITLRouteSnapshotV2,
    fingerprint: str,
) -> bool:
    return (
        doc.get("fingerprint") == fingerprint
        and _restore_utc_datetimes(doc.get("spec")) == spec.model_dump(mode="python")
        and _restore_utc_datetimes(doc.get("route")) == route.model_dump(mode="python")
    )


def _interaction_from_doc(doc: dict[str, Any]) -> StoredHITLInteraction:
    abandoned = doc.get("abandoned")
    abandoned_tuple = (
        (str(abandoned["call_record_id"]), str(abandoned["reason"]))
        if isinstance(abandoned, dict)
        else None
    )
    return StoredHITLInteraction(
        interaction_id=str(doc["interaction_id"]),
        spec=A2AInteractionSpec.model_validate(_restore_utc_datetimes(doc.get("spec"))),
        route=HITLRouteSnapshotV2.model_validate(
            _restore_utc_datetimes(doc.get("route"))
        ),
        fingerprint=str(doc.get("fingerprint") or ""),
        eligible=bool(doc.get("eligible")),
        abandoned=abandoned_tuple,
        published=bool(doc["published"]),
    )


def _changed(result: Any) -> bool:
    return bool(
        getattr(result, "modified_count", 0) or getattr(result, "matched_count", 0)
    )


__all__ = ["HITL_INTERACTIONS_COLLECTION", "MongoHITLApplicationStore"]
