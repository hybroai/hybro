from __future__ import annotations

from copy import deepcopy
from typing import Any

from pymongo import ReturnDocument


def _matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(document, branch) for branch in expected):
                return False
            continue
        if isinstance(expected, dict) and set(expected) == {"$exists"}:
            if (key in document) != bool(expected["$exists"]):
                return False
            continue
        if isinstance(expected, dict) and "$lte" in expected:
            value = document.get(key)
            if value is None or value > expected["$lte"]:
                return False
            continue
        if document.get(key) != expected:
            return False
    return True


def _apply(document: dict[str, Any], update: dict[str, Any]) -> None:
    if "$set" in update:
        document.update(deepcopy(update["$set"]))
    if "$inc" in update:
        for key, amount in update["$inc"].items():
            document[key] = int(document.get(key) or 0) + int(amount)
    if "$setOnInsert" in update:
        for key, value in update["$setOnInsert"].items():
            document.setdefault(key, deepcopy(value))


class FakeCollection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.indexes: list[tuple[Any, dict[str, Any]]] = []

    async def create_index(self, keys: Any, **kwargs: Any) -> str:
        self.indexes.append((keys, kwargs))
        return str(kwargs.get("name") or "index")

    async def find_one(self, query: dict, **kwargs: Any) -> dict | None:
        for document in self.documents:
            if _matches(document, query):
                return deepcopy(document)
        return None

    async def find(self, query: dict, **kwargs: Any) -> list[dict]:
        rows = [deepcopy(doc) for doc in self.documents if _matches(doc, query)]
        sort = kwargs.get("sort")
        if sort:
            for key, direction in reversed(sort):
                rows.sort(
                    key=lambda row: row.get(key),
                    reverse=direction < 0,
                )
        projection = kwargs.get("projection")
        if projection:
            rows = [
                {key: row.get(key) for key in projection if key in row} for row in rows
            ]
        limit = kwargs.get("limit")
        if limit is not None:
            rows = rows[:limit]
        return rows

    async def find_one_and_update(
        self, query: dict, update: dict, **kwargs: Any
    ) -> dict | None:
        for document in self.documents:
            if _matches(document, query):
                _apply(document, update)
                return deepcopy(document)
        if not kwargs.get("upsert"):
            return None
        document = {}
        _apply(document, update)
        self.documents.append(document)
        if kwargs.get("return_document") == ReturnDocument.BEFORE:
            return None
        return deepcopy(document)

    async def insert_one(self, document: dict) -> str:
        self.documents.append(deepcopy(document))
        return str(len(self.documents))

    async def update_one(self, query: dict, update: dict) -> bool:
        for document in self.documents:
            if _matches(document, query):
                _apply(document, update)
                return True
        return False


class FakeMongoDAL:
    def __init__(self) -> None:
        self.collections: dict[str, FakeCollection] = {}

    def collection(self, name: str) -> FakeCollection:
        return self.collections.setdefault(name, FakeCollection())


class FakeAgentRepository:
    def __init__(self) -> None:
        self.agents: dict[str, dict[str, Any]] = {}

    async def get_by_id(self, agent_id: str) -> dict[str, Any] | None:
        doc = self.agents.get(agent_id)
        return deepcopy(doc) if doc is not None else None

    async def get_by_source(self, source: str) -> list[dict[str, Any]]:
        return [
            deepcopy(doc) for doc in self.agents.values() if doc.get("source") == source
        ]

    async def upsert(self, agent_id: str, data: dict[str, Any]) -> None:
        self.agents[agent_id] = deepcopy(data)

    async def mark_agents_inactive(self, agent_ids: list[str], *, source: str) -> int:
        count = 0
        for agent_id in agent_ids:
            doc = self.agents.get(agent_id)
            if doc is None or doc.get("source") != source:
                continue
            if doc.get("agent_status") != "inactive":
                doc["agent_status"] = "inactive"
                count += 1
        return count


class FakeHarnessRouterClient:
    def __init__(self) -> None:
        self.harnesses: list[dict[str, Any]] = []
        self.created: list[dict[str, Any]] = []
        self.responses: dict[str, dict[str, Any]] = {}
        self.canceled: list[str] = []
        self.list_error: Exception | None = None
        self.create_error: Exception | None = None
        self.list_calls = 0
        self.on_create: Any = None

    async def list_harnesses(self) -> list[dict[str, Any]]:
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return list(self.harnesses)

    async def create_response(
        self,
        harness_id: str,
        input_text: str,
        *,
        previous_response_id: str | None = None,
        background: bool = True,
    ) -> dict[str, Any]:
        self.created.append(
            {
                "harness_id": harness_id,
                "input": input_text,
                "previous_response_id": previous_response_id,
                "background": background,
            }
        )
        if self.on_create is not None:
            await self.on_create(harness_id, input_text)
        if self.create_error is not None:
            raise self.create_error
        response_id = f"resp-{len(self.created)}"
        self.responses.setdefault(
            response_id, {"id": response_id, "status": "in_progress"}
        )
        return dict(self.responses[response_id])

    async def get_response(self, response_id: str) -> dict[str, Any]:
        return dict(self.responses.get(response_id) or {"id": response_id})

    async def cancel_response(self, response_id: str) -> dict[str, Any]:
        self.canceled.append(response_id)
        return {"id": response_id, "status": "canceled"}

    async def aclose(self) -> None:
        return None
