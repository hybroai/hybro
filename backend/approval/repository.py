"""``core_questions``: one record per Question; every write is part of a commit."""

from __future__ import annotations

from typing import Any

from approval.models import Answer, EndStatus, Question
from common.protocols import MongoDAL
from common.utils.mongo_indexes import create_index
from events import Change

QUESTIONS_COLLECTION = "core_questions"


class MongoQuestionRepository:
    def __init__(self, mongo: MongoDAL) -> None:
        self._mongo = mongo

    async def ensure_indexes(self) -> None:
        collection = self._mongo.collection(QUESTIONS_COLLECTION)
        for keys, name, extra in (
            ([("question_id", 1)], "core_question_id_unique", {"unique": True}),
            ([("session_id", 1), ("step_id", 1)], "core_question_step", {}),
            # The owner's list reads the oldest pending ones.
            (
                [("asked_by", 1), ("asked_at", 1)],
                "core_question_pending",
                {"partialFilterExpression": {"status": "pending"}},
            ),
        ):
            await create_index(
                collection,
                QUESTIONS_COLLECTION,
                keys,
                name=name,
                critical=True,
                **extra,
            )

    async def create(self, change: Change, question: Question) -> None:
        await change.collection(QUESTIONS_COLLECTION).insert_one(question.to_doc())

    async def end(
        self,
        change: Change,
        *,
        session_id: str,
        step_id: str,
        status: EndStatus,
        answer: Answer | None,
        question_id: str | None,
    ) -> Question:
        """End the Step's pending Question; ``Lost`` when it has none, or when
        ``question_id`` names another."""
        query: dict[str, Any] = {
            "session_id": session_id,
            "step_id": step_id,
            "status": "pending",
        }
        if question_id is not None:
            query["question_id"] = question_id
        document = await change.collection(QUESTIONS_COLLECTION).find_one_and_update(
            query,
            {
                "$set": {
                    "status": status,
                    "answer": answer,
                    "answered_by": "owner" if answer is not None else None,
                    "ended_at": change.at,
                }
            },
            projection={"_id": 0},
        )
        return Question.from_doc(document)

    async def delete(self, change: Change, session_id: str) -> None:
        """Delete the Session's Questions."""
        await change.collection(QUESTIONS_COLLECTION).delete_many(
            {"session_id": session_id}
        )

    async def get(self, session_id: str, question_id: str) -> Question | None:
        document = await self._mongo.collection(QUESTIONS_COLLECTION).find_one(
            {"session_id": session_id, "question_id": question_id}
        )
        return Question.from_doc(document) if document else None

    async def for_steps(self, session_id: str, step_ids: list[str]) -> list[Question]:
        """Every Question of these Steps, oldest first."""
        if not step_ids:
            return []
        documents = await self._mongo.collection(QUESTIONS_COLLECTION).find(
            {"session_id": session_id, "step_id": {"$in": step_ids}},
            sort=[("asked_at", 1)],
        )
        return [Question.from_doc(document) for document in documents]

    async def oldest_pending(self, session_id: str) -> Question | None:
        documents = await self._mongo.collection(QUESTIONS_COLLECTION).find(
            {"session_id": session_id, "status": "pending"},
            # ``_id`` orders two asked in one millisecond.
            sort=[("asked_at", 1), ("_id", 1)],
            limit=1,
        )
        return Question.from_doc(documents[0]) if documents else None

    async def waiting_sessions(self, *, limit: int) -> list[str]:
        """The Sessions of the ``limit`` oldest pending Questions, each once, the
        one that waits longest first."""
        documents = await self._mongo.collection(QUESTIONS_COLLECTION).find(
            {"asked_by": "rule", "status": "pending"},
            projection={"_id": 0, "session_id": 1},
            sort=[("asked_at", 1)],
            limit=limit,
        )
        return list(dict.fromkeys(document["session_id"] for document in documents))

    async def expiring(self, *, after: str, limit: int) -> list[Question]:
        """The pending Questions that have a limit, in question id order after
        ``after``."""
        documents = await self._mongo.collection(QUESTIONS_COLLECTION).find(
            {
                "question_id": {"$gt": after},
                "status": "pending",
                "expires_at": {"$ne": None},
            },
            sort=[("question_id", 1)],
            limit=limit,
        )
        return [Question.from_doc(document) for document in documents]


__all__ = ["QUESTIONS_COLLECTION", "MongoQuestionRepository"]
