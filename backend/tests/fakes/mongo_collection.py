"""A small in-memory stand-in for the Mongo collection adapter.

It implements the subset the session store uses: equality, ``$ne``, ``$in``,
``$exists``, ``$gt``, ``$gte`` and ``$type: "string"`` filters, ``$or``,
``$and``, the
update operators ``$set``, ``$setOnInsert``, ``$max``, ``$inc`` and ``$unset``,
upserts, sorting, limits, and unique indexes (a duplicate raises
``DuplicateKeyError`` as the server does). A ``$set`` path may name one
level of a nested document (``files.<key>``), as may ``$unset``, a filter and a
sort, and a projection one level of a nested document or of each document of an
array (``calls.tool_name``).
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
from itertools import count
from typing import Any

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

_MISSING = object()


def _value(doc: dict[str, Any], key: str) -> Any:
    head, dot, rest = key.partition(".")
    if not dot:
        return doc.get(key, _MISSING)
    nested = doc.get(head)
    return _value(nested, rest) if isinstance(nested, dict) else _MISSING


def _unset(doc: dict[str, Any], key: str) -> bool:
    head, dot, rest = key.partition(".")
    target = (doc.get(head) or {}) if dot else doc
    return target.pop(rest or head, _MISSING) is not _MISSING


def _present(value: Any) -> bool:
    return value is not _MISSING and value is not None


_OPERATORS: dict[str, Callable[[Any, Any], bool]] = {
    "$ne": lambda value, operand: value is _MISSING or value != operand,
    # As in MongoDB, ``None`` in the list also matches a missing field.
    "$in": lambda value, operand: (
        None in operand if value is _MISSING else value in operand
    ),
    "$exists": lambda value, operand: (value is not _MISSING) == bool(operand),
    "$gt": lambda value, operand: _present(value) and value > operand,
    "$lt": lambda value, operand: _present(value) and value < operand,
    "$gte": lambda value, operand: _present(value) and value >= operand,
    "$lte": lambda value, operand: _present(value) and value <= operand,
    "$type": lambda value, operand: (
        (operand == "string" and isinstance(value, str))
        or (operand == "date" and isinstance(value, datetime))
    ),
}


def _matches_condition(value: Any, condition: Any) -> bool:
    if isinstance(condition, dict) and any(key.startswith("$") for key in condition):
        return all(_OPERATORS[op](value, operand) for op, operand in condition.items())
    if value is _MISSING:
        return condition is None
    return value == condition


def matches(doc: dict[str, Any], query: dict[str, Any]) -> bool:
    for key, condition in query.items():
        if key == "$or":
            if not any(matches(doc, branch) for branch in condition):
                return False
            continue
        if key == "$and":
            if not all(matches(doc, branch) for branch in condition):
                return False
            continue
        head, dot, rest = key.partition(".")
        if dot and isinstance(doc.get(head), list):
            # An array of documents matches when one element does, as
            # MongoDB reads a dotted path through an array.
            if not any(
                isinstance(item, dict) and matches(item, {rest: condition})
                for item in doc[head]
            ):
                return False
            continue
        if not _matches_condition(_value(doc, key), condition):
            return False
    return True


class FakeCollection:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self._ids = count(1)
        self.rows: list[dict[str, Any]] = []
        for row in rows or []:
            self.rows.append({"_id": next(self._ids), **deepcopy(row)})
        self.indexes: dict[str, dict[str, Any]] = {"_id_": {"key": [("_id", 1)]}}
        self.fail_update_one: Exception | None = None

    # -- indexes ---------------------------------------------------------------

    async def create_index(self, keys: list[tuple], **kwargs: Any) -> str:
        name = kwargs["name"]
        self.indexes[name] = {"key": list(keys), **kwargs}
        return name

    async def index_information(self) -> dict[str, Any]:
        return deepcopy(self.indexes)

    async def drop_index(self, name: str) -> None:
        self.indexes.pop(name)

    def _check_unique(self, candidate: dict[str, Any], skip: dict | None) -> None:
        for index in self.indexes.values():
            if not index.get("unique"):
                continue
            fields = [key for key, _direction in index["key"]]
            partial = index.get("partialFilterExpression")
            if partial and not matches(candidate, partial):
                continue
            key = tuple(candidate.get(f) for f in fields)
            for row in self.rows:
                if row is skip:
                    continue
                if partial and not matches(row, partial):
                    continue
                if tuple(row.get(f) for f in fields) == key:
                    raise DuplicateKeyError(f"duplicate key {index['key']}")

    # -- reads -----------------------------------------------------------------

    @staticmethod
    def _project(row: dict[str, Any], projection: dict | None) -> dict[str, Any]:
        doc = deepcopy(row)
        if not projection:
            return doc
        if projection.get("_id") == 0 and len(projection) == 1:
            doc.pop("_id", None)
            return doc
        kept = {key for key, flag in projection.items() if flag and key != "_id"}
        projected = {key: value for key, value in doc.items() if key in kept}
        # One level of a dotted path, such as ``loop_state.transcript``, or of
        # each document of an array, such as ``calls.tool_name``.
        for path in sorted(kept):
            head, dot, tail = path.partition(".")
            if not dot:
                continue
            if isinstance(doc.get(head), dict) and tail in doc[head]:
                projected.setdefault(head, {})[tail] = doc[head][tail]
            elif isinstance(doc.get(head), list):
                items = projected.setdefault(head, [{} for _ in doc[head]])
                for item, source in zip(items, doc[head], strict=True):
                    if isinstance(source, dict) and tail in source:
                        item[tail] = source[tail]
        if projection.get("_id", 1):
            projected["_id"] = doc["_id"]
        return projected

    async def find_one(self, query: dict, **kwargs: Any) -> dict | None:
        rows = await self.find(query, **kwargs, limit=1)
        return rows[0] if rows else None

    async def distinct(self, key: str, query: dict | None = None) -> list:
        values = [_value(row, key) for row in self.rows if matches(row, query or {})]
        return list(dict.fromkeys(value for value in values if value is not _MISSING))

    async def find(self, query: dict, **kwargs: Any) -> list[dict]:
        rows = [row for row in self.rows if matches(row, query)]
        for key, direction in reversed(kwargs.get("sort") or []):
            rows.sort(key=lambda row, key=key: _value(row, key), reverse=direction < 0)
        limit = kwargs.get("limit")
        if limit:
            rows = rows[:limit]
        return [self._project(row, kwargs.get("projection")) for row in rows]

    async def count(self, query: dict) -> int:
        return len([row for row in self.rows if matches(row, query)])

    # -- writes ----------------------------------------------------------------

    async def delete_one(self, query: dict) -> bool:
        for index, row in enumerate(self.rows):
            if matches(row, query):
                del self.rows[index]
                return True
        return False

    async def delete_many(self, query: dict) -> int:
        before = len(self.rows)
        self.rows = [row for row in self.rows if not matches(row, query)]
        return before - len(self.rows)

    async def insert_one(self, document: dict) -> str:
        row = {"_id": next(self._ids), **deepcopy(document)}
        self._check_unique(row, None)
        self.rows.append(row)
        return str(row["_id"])

    def _apply(self, row: dict[str, Any], update: dict, *, inserting: bool) -> bool:
        changed = False
        for key, value in update.get("$set", {}).items():
            head, dot, tail = key.partition(".")
            if dot:
                nested = row.setdefault(head, {})
                changed |= nested.get(tail, _MISSING) != value
                nested[tail] = deepcopy(value)
                continue
            changed |= row.get(key, _MISSING) != value
            row[key] = deepcopy(value)
        if inserting:
            for key, value in update.get("$setOnInsert", {}).items():
                row[key] = deepcopy(value)
                changed = True
        for key, value in update.get("$max", {}).items():
            current = row.get(key)
            if current is None or value > current:
                row[key] = deepcopy(value)
                changed = True
        for key, value in update.get("$inc", {}).items():
            row[key] = row.get(key, 0) + value
            changed = True
        for key in update.get("$unset", {}):
            changed |= _unset(row, key)
        return changed

    async def _update(
        self, query: dict, update: dict, *, upsert: bool
    ) -> tuple[dict | None, bool]:
        """The updated row and whether it was inserted."""
        for row in self.rows:
            if matches(row, query):
                candidate = deepcopy(row)
                self._apply(candidate, update, inserting=False)
                self._check_unique(candidate, row)
                self._apply(row, update, inserting=False)
                return row, False
        if not upsert:
            return None, False
        row = {
            "_id": next(self._ids),
            **{
                key: deepcopy(value)
                for key, value in query.items()
                if not key.startswith("$") and not isinstance(value, dict)
            },
        }
        self._apply(row, update, inserting=True)
        self._check_unique(row, None)
        self.rows.append(row)
        return row, True

    async def update_one(self, query: dict, update: dict, **kwargs: Any) -> bool:
        if self.fail_update_one is not None:
            raise self.fail_update_one
        before = [deepcopy(row) for row in self.rows]
        row, inserted = await self._update(
            query, update, upsert=bool(kwargs.get("upsert"))
        )
        if row is None:
            return False
        return inserted or row not in before

    async def find_one_and_update(
        self, query: dict, update: dict, **kwargs: Any
    ) -> dict | None:
        before = None
        for row in self.rows:
            if matches(row, query):
                before = self._project(row, kwargs.get("projection"))
                break
        row, _inserted = await self._update(
            query, update, upsert=bool(kwargs.get("upsert"))
        )
        if row is None:
            return None
        if kwargs.get("return_document") is ReturnDocument.AFTER:
            return self._project(row, kwargs.get("projection"))
        return before


class FakeMongo:
    """``MongoDAL.collection`` over named fake collections."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.collections: dict[str, FakeCollection] = {
            name: FakeCollection(docs) for name, docs in (rows or {}).items()
        }

    def collection(self, name: str) -> FakeCollection:
        return self.collections.setdefault(name, FakeCollection())


__all__ = ["FakeCollection", "FakeMongo", "matches"]
