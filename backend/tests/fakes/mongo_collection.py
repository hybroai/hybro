"""A small in-memory stand-in for the Mongo collection adapter.

It implements the subset the session store uses: equality, ``$ne``, ``$in``,
``$exists``, ``$gt``, ``$gte``, ``$elemMatch`` and ``$type: "string"`` filters,
``$or``, ``$and``, the update operators ``$set``, ``$setOnInsert``, ``$max``,
``$inc``, ``$unset``, ``$push``, ``$addToSet`` and ``$pull``, upserts, sorting, limits, and unique indexes (a duplicate raises
``DuplicateKeyError`` as the server does). A ``$set`` path may name one
level of a nested document (``files.<key>``), as may ``$unset``, a filter and a
sort, and a projection one level of a nested document or of each document of an
array (``calls.tool_name``).

``FakeMongo`` also runs transactions: ``start_session()`` gives a session whose
``start_transaction`` and ``with_transaction`` serialize commits behind one lock,
pass writes made through ``raw_collection`` with ``session=`` into an undo log,
and restore them when the block raises or a commit is made to fail. A write to a
``core_*`` collection made without the open commit's session raises
``AssertionError``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime
from itertools import count
from typing import Any

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError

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


def _set(doc: dict[str, Any], key: str, value: Any) -> bool:
    head, dot, rest = key.partition(".")
    if rest.startswith("$["):
        # ``array_filters`` is not read, so only one element can be the right one.
        [item] = doc[head]
        return _set(item, rest.partition(".")[2], value)
    target = doc.setdefault(head, {}) if dot else doc
    changed = target.get(rest or head, _MISSING) != value
    target[rest or head] = deepcopy(value)
    return changed


def _update_arrays(doc: dict[str, Any], update: dict[str, Any]) -> bool:
    changed = False
    for operator in ("$push", "$addToSet"):
        for key, value in update.get(operator, {}).items():
            items = doc.setdefault(key, [])
            if operator == "$push" or value not in items:
                items.append(deepcopy(value))
                changed = True
    for key, query in update.get("$pull", {}).items():
        items = doc.get(key, [])
        kept = [item for item in items if not matches(item, query)]
        if len(kept) < len(items):
            doc[key] = kept
            changed = True
    return changed


def _present(value: Any) -> bool:
    return value is not _MISSING and value is not None


_OPERATORS: dict[str, Callable[[Any, Any], bool]] = {
    "$ne": lambda value, operand: value is _MISSING or value != operand,
    # As in MongoDB, ``None`` in the list also matches a missing field.
    "$in": lambda value, operand: (
        None in operand if value is _MISSING else value in operand
    ),
    "$nin": lambda value, operand: (
        None not in operand if value is _MISSING else value not in operand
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
    "$elemMatch": lambda value, operand: (
        isinstance(value, list) and any(matches(item, operand) for item in value)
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


_CORE_PREFIX = "core_"


class _InsertResult:
    def __init__(self, inserted_id: Any) -> None:
        self.inserted_id = inserted_id


class _DeleteResult:
    def __init__(self, deleted_count: int) -> None:
        self.deleted_count = deleted_count


class _FakeCursor:
    """What Motor's ``find`` returns: the read runs at ``to_list``."""

    def __init__(self, read: Callable[[], Awaitable[list[dict]]]) -> None:
        self._read = read

    async def to_list(self, length: int | None) -> list[dict]:
        rows = await self._read()
        return rows if length is None else rows[:length]


class FakeCollection:
    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        name: str = "",
        mongo: FakeMongo | None = None,
    ) -> None:
        self.name = name
        self._mongo = mongo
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
        if any(row["_id"] == candidate["_id"] for row in self.rows if row is not skip):
            raise DuplicateKeyError("duplicate key _id")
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

    def _refuse_core_write(self) -> None:
        if self.name.startswith(_CORE_PREFIX):
            raise AssertionError(
                f"{self.name} is written only inside a commit, with its session"
            )

    @property
    def raw_collection(self) -> _RawFakeCollection:
        return _RawFakeCollection(self)

    async def delete_one(self, query: dict) -> bool:
        self._refuse_core_write()
        for index, row in enumerate(self.rows):
            if matches(row, query):
                del self.rows[index]
                return True
        return False

    async def delete_many(self, query: dict) -> int:
        self._refuse_core_write()
        return self._delete_many(query)

    def _delete_many(self, query: dict) -> int:
        before = len(self.rows)
        self.rows = [row for row in self.rows if not matches(row, query)]
        return before - len(self.rows)

    async def insert_one(self, document: dict) -> str:
        self._refuse_core_write()
        return self._insert(document)

    def _insert(self, document: dict) -> str:
        row = {"_id": next(self._ids), **deepcopy(document)}
        self._check_unique(row, None)
        self.rows.append(row)
        return str(row["_id"])

    def _apply(self, row: dict[str, Any], update: dict, *, inserting: bool) -> bool:
        changed = False
        for key, value in update.get("$set", {}).items():
            changed |= _set(row, key, value)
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
        return _update_arrays(row, update) or changed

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
        self._refuse_core_write()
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
        self._refuse_core_write()
        return await self._find_one_and_update(query, update, **kwargs)

    async def _find_one_and_update(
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


class _RawFakeCollection:
    """Motor's shape of a fake collection: writes take ``session=``."""

    def __init__(self, collection: FakeCollection) -> None:
        self._collection = collection

    @property
    def name(self) -> str:
        return self._collection.name

    def _writing(self, session: FakeClientSession | None) -> None:
        collection = self._collection
        mongo = collection._mongo
        active = mongo._active if mongo is not None else None
        if session is not None and session is active:
            session._remember(collection)
            return
        if collection.name.startswith(_CORE_PREFIX):
            raise AssertionError(
                f"{collection.name} is written only inside a commit, with its session"
            )

    async def find_one(
        self, query: dict, session: FakeClientSession | None = None, **kwargs: Any
    ) -> dict | None:
        return await self._collection.find_one(query, **kwargs)

    def find(
        self, query: dict, session: FakeClientSession | None = None, **kwargs: Any
    ) -> _FakeCursor:
        return _FakeCursor(lambda: self._collection.find(query, **kwargs))

    async def delete_many(
        self, query: dict, session: FakeClientSession | None = None
    ) -> _DeleteResult:
        self._writing(session)
        return _DeleteResult(self._collection._delete_many(query))

    async def drop(self) -> None:
        self._writing(None)
        self._collection.rows = []

    async def insert_one(
        self, document: dict, session: FakeClientSession | None = None
    ) -> _InsertResult:
        self._writing(session)
        return _InsertResult(self._collection._insert(document))

    async def insert_many(
        self, documents: list[dict], session: FakeClientSession | None = None
    ) -> list[_InsertResult]:
        self._writing(session)
        return [_InsertResult(self._collection._insert(doc)) for doc in documents]

    async def find_one_and_update(
        self,
        query: dict,
        update: dict,
        session: FakeClientSession | None = None,
        **kwargs: Any,
    ) -> dict | None:
        self._writing(session)
        return await self._collection._find_one_and_update(query, update, **kwargs)


def _transient(exc: BaseException) -> bool:
    return isinstance(exc, PyMongoError) and exc.has_error_label(
        "TransientTransactionError"
    )


class FakeClientSession:
    """One client session; ``with_transaction`` as Motor runs it."""

    def __init__(self, mongo: FakeMongo) -> None:
        self._mongo = mongo
        self._undo: dict[int, tuple[FakeCollection, list[dict[str, Any]]]] = {}

    def _remember(self, collection: FakeCollection) -> None:
        self._undo.setdefault(id(collection), (collection, deepcopy(collection.rows)))

    def _abort(self) -> None:
        for collection, rows in self._undo.values():
            collection.rows = rows
        self._undo = {}
        self._mongo._active = None

    @asynccontextmanager
    async def start_transaction(self) -> AsyncIterator[None]:
        """Commits at the end of the block; an error, there too, aborts."""
        mongo = self._mongo
        async with mongo._commit_lock:
            self._undo = {}
            mongo._active = self
            try:
                yield
                if mongo.fail_next_commits > 0:
                    mongo.fail_next_commits -= 1
                    raise transient_error()
                if mongo.fail_commit is not None:
                    error, mongo.fail_commit = mongo.fail_commit, None
                    raise error
            except BaseException:
                self._abort()
                raise
            self._undo = {}
            mongo._active = None

    async def with_transaction(
        self, callback: Callable[[FakeClientSession], Awaitable[Any]]
    ) -> Any:
        while True:
            # Another commit may come between two attempts, as on the server.
            try:
                async with self.start_transaction():
                    return await callback(self)
            except BaseException as exc:
                if not _transient(exc):
                    raise


def transient_error() -> OperationFailure:
    """A write conflict as the server labels it inside a transaction."""
    return OperationFailure(
        "WriteConflict",
        code=112,
        details={"errorLabels": ["TransientTransactionError"]},
    )


class FakeMongo:
    """``MongoDAL.collection`` over named fake collections, with transactions.

    ``fail_next_commits`` makes that many commits fail with a transient
    error, so ``with_transaction`` reruns the callback; ``fail_commit`` makes
    the next commit raise that error.
    """

    def __init__(
        self,
        rows: dict[str, list[dict[str, Any]]] | None = None,
        *,
        transactions: bool = True,
    ) -> None:
        self.collections: dict[str, FakeCollection] = {
            name: FakeCollection(docs, name=name, mongo=self)
            for name, docs in (rows or {}).items()
        }
        self._transactions = transactions
        self._commit_lock = asyncio.Lock()
        self._active: FakeClientSession | None = None
        self.fail_next_commits = 0
        self.fail_commit: BaseException | None = None

    def collection(self, name: str) -> FakeCollection:
        if name not in self.collections:
            self.collections[name] = FakeCollection(name=name, mongo=self)
        return self.collections[name]

    async def supports_transactions(self) -> bool:
        return self._transactions

    def start_session(self) -> Any:
        @asynccontextmanager
        async def session_context() -> AsyncIterator[FakeClientSession]:
            yield FakeClientSession(self)

        return session_context()


__all__ = [
    "FakeClientSession",
    "FakeCollection",
    "FakeMongo",
    "matches",
    "transient_error",
]
