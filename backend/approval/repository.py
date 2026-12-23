"""``core_questions``: one record per Question; every write is part of a commit."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from approval.models import AnsweredBy, EndStatus, Question
from common.dto.question import QuestionAnswer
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
        question_id: str | None,
        answer: QuestionAnswer | None = None,
        answered_by: AnsweredBy | None = None,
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
        ended: dict[str, Any] = {
            "status": status,
            "answer": answer.decision if answer is not None else None,
            "answered_by": answered_by,
            "ended_at": change.at,
        }
        if answer is not None and answer.text is not None:
            ended["answer_text"] = answer.text
        if answer is not None and answer.items is not None:
            ended["answer_items"] = [i.model_dump(mode="json") for i in answer.items]
        document = await change.collection(QUESTIONS_COLLECTION).find_one_and_update(
            query,
            {"$set": ended},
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

    async def pending_from_agent(
        self, session_id: str, step_ids: list[str]
    ) -> list[Question]:
        """The pending agent's questions of these Steps: at most one of each."""
        if not step_ids:
            return []
        documents = await self._mongo.collection(QUESTIONS_COLLECTION).find(
            {
                "session_id": session_id,
                "step_id": {"$in": step_ids},
                "asked_by": "agent",
                "status": "pending",
            }
        )
        return [Question.from_doc(document) for document in documents]

    async def count_from_agent(
        self, change: Change, session_id: str, step_id: str
    ) -> int:
        """How many questions the agent has asked in this Step."""
        documents = await change.collection(QUESTIONS_COLLECTION).find(
            {"session_id": session_id, "step_id": step_id, "asked_by": "agent"},
            projection={"_id": 0, "question_id": 1},
        )
        return len(documents)

    async def oldest_pending(self, session_id: str) -> Question | None:
        """The check rule's question that waits longest for the owner."""
        documents = await self._mongo.collection(QUESTIONS_COLLECTION).find(
            {"session_id": session_id, "asked_by": "rule", "status": "pending"},
            # ``_id`` orders two asked in one millisecond.
            sort=[("asked_at", 1), ("_id", 1)],
            limit=1,
        )
        return Question.from_doc(documents[0]) if documents else None

    async def waiting_sessions(self, *, limit: int, seen: Sequence[str]) -> list[str]:
        """The Sessions of the ``limit`` check rules' questions that wait longest
        for the owner, each once, the longest wait first, without those in ``seen``."""
        query: dict[str, Any] = {"asked_by": "rule", "status": "pending"}
        if seen:
            query["session_id"] = {"$nin": list(seen)}
        documents = await self._mongo.collection(QUESTIONS_COLLECTION).find(
            query,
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
