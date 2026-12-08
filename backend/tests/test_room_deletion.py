from __future__ import annotations

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from chat.service import ChatService
from conversation.deletion import (
    RoomDeletionLifecycle,
    RoomDeletionService,
    RoomFileDeletionLifecycle,
)
from tests.orchestrator_harness.a2a_in_memory import InMemoryRoomEpochStore

from ._orchestrator_helpers import NOW


def _room_lifecycle(*, owner: str | None = "owner", delete: bool = True):
    return SimpleNamespace(
        get_room_owner=AsyncMock(return_value=owner),
        cleanup_room_owned_data=AsyncMock(return_value={}),
        delete_room=AsyncMock(return_value=delete),
        delete_room_in_deletion=AsyncMock(return_value=delete),
    )


def _file_lifecycle(*, deletion_id: str | None = "deletion-1", drained=True):
    return SimpleNamespace(
        begin_room_deletion=AsyncMock(return_value=deletion_id),
        wait_for_room_writes=AsyncMock(return_value=drained),
        set_deletion_phase=AsyncMock(return_value=True),
        delete_for_room=AsyncMock(return_value=0),
        delete_room_state=AsyncMock(return_value=True),
    )


def _memory_cleanup(*, result=True):
    return SimpleNamespace(delete_room_memory=AsyncMock(return_value=result))


def _event_log(*, error: Exception | None = None):
    return SimpleNamespace(delete_room=AsyncMock(return_value=3, side_effect=error))


def _service(*, room=None, files=None, memory=None, event_log=None):
    return RoomDeletionService(
        room_lifecycle=room or _room_lifecycle(),
        file_lifecycle=files or _file_lifecycle(),
        memory_cleanup=memory if memory is not None else _memory_cleanup(),
        event_log=event_log or _event_log(),
    )


@pytest.mark.parametrize(
    ("requesting_user_id", "owner", "status", "error"),
    [
        ("owner", None, 404, "Room not found"),
        ("intruder", "owner", 403, "Forbidden"),
    ],
)
async def test_request_and_owner_validation(requesting_user_id, owner, status, error):
    room = _room_lifecycle(owner=owner)

    response = await _service(room=room).delete_room_by_room_id(
        "room-1", requesting_user_id=requesting_user_id
    )

    assert response.success is False
    assert response.status_code == status
    assert response.error == error
    room.delete_room.assert_not_awaited()
    room.cleanup_room_owned_data.assert_not_awaited()


@pytest.mark.parametrize(
    ("deletion_id", "drained", "error"),
    [
        (None, True, "Room deletion could not be started"),
        ("deletion-1", False, "Room still has active writes"),
    ],
)
async def test_begin_or_write_drain_conflict_returns_409(deletion_id, drained, error):
    room = _room_lifecycle()
    files = _file_lifecycle(deletion_id=deletion_id, drained=drained)

    response = await _service(room=room, files=files).delete_room_by_room_id(
        "room-1", requesting_user_id="owner"
    )

    assert response.success is False
    assert response.status_code == 409
    assert response.error == error
    room.delete_room.assert_not_awaited()
    room.cleanup_room_owned_data.assert_not_awaited()


async def test_production_deletion_preserves_strict_phase_and_cleanup_order():
    events: list[str] = []

    def record(name, result):
        async def effect(*args, **kwargs):
            events.append(name)
            return result

        return effect

    room = _room_lifecycle()
    files = _file_lifecycle()
    memory = _memory_cleanup()
    room.get_room_owner.side_effect = record("owner", "owner")
    files.begin_room_deletion.side_effect = record("begin", "deletion-1")
    files.wait_for_room_writes.side_effect = record("drain", True)

    async def record_phase(conversation_id, deletion_id, phase):
        events.append(f"phase:{phase}")
        return True

    files.set_deletion_phase.side_effect = record_phase
    memory.delete_room_memory.side_effect = record("memory", True)
    files.delete_for_room.side_effect = record("files", 0)
    files.delete_room_state.side_effect = record("room-state", True)
    room.cleanup_room_owned_data.side_effect = record("owned-data", {})
    room.delete_room.side_effect = record("delete-room", True)
    event_log = _event_log()
    event_log.delete_room.side_effect = record("event-log", 3)

    response = await _service(
        room=room, files=files, memory=memory, event_log=event_log
    ).delete_room_by_room_id("room-1", requesting_user_id="owner")

    assert response.success is True
    assert response.status_code == 200
    assert events == [
        "owner",
        "begin",
        "drain",
        "phase:cleaning",
        "memory",
        "files",
        "room-state",
        "owned-data",
        "event-log",
        "phase:finalizing",
        "delete-room",
    ]


async def test_deletion_deactivates_epoch_tombstone_survives_and_recreation_increments():
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    epoch_cleanup = SimpleNamespace(delete_by_epoch=AsyncMock(return_value=1))
    room = _room_lifecycle()
    files = _file_lifecycle()

    service = RoomDeletionService(
        room_lifecycle=room,
        file_lifecycle=files,
        memory_cleanup=_memory_cleanup(),
        epoch_store=epoch_store,
        orchestrator_epoch_cleanup=epoch_cleanup,
        event_log=_event_log(),
    )

    response = await service.delete_room_by_room_id(
        "room-1", requesting_user_id="owner"
    )

    assert response.success is True
    assert await epoch_store.read_active("room-1") is None
    tombstone = await epoch_store.read("room-1")
    assert tombstone is not None
    assert tombstone.active is False
    assert tombstone.epoch == 1
    assert tombstone.deletion_id == "deletion-1"
    epoch_cleanup.delete_by_epoch.assert_awaited_once_with("room-1", 1)

    outcome, recreated = await epoch_store.activate(
        "room-1", "create-2", activated_at=NOW
    )
    assert outcome == "accepted"
    assert recreated.epoch == 2
    assert await epoch_store.verify_active("room-1", 2)
    assert not await epoch_store.verify_active("room-1", 1)


async def test_deletion_epoch_conflict_returns_409_before_cleanup():
    class ConflictingEpochStore(InMemoryRoomEpochStore):
        async def deactivate(
            self, conversation_id, epoch, deletion_id, *, deactivated_at
        ):
            return "conflict", None

    epoch_store = ConflictingEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    room = _room_lifecycle()
    files = _file_lifecycle()
    service = RoomDeletionService(
        room_lifecycle=room,
        file_lifecycle=files,
        memory_cleanup=_memory_cleanup(),
        epoch_store=epoch_store,
        event_log=_event_log(),
    )

    response = await service.delete_room_by_room_id(
        "room-1", requesting_user_id="owner"
    )

    assert response.success is False
    assert response.status_code == 409
    assert response.error == "Room epoch deactivation failed"
    files.delete_for_room.assert_not_awaited()
    room.delete_room.assert_not_awaited()


@pytest.mark.parametrize("failure", ["memory", "files", "owned", "event_log"])
async def test_cleanup_failure_stops_before_finalizing(failure):
    room = _room_lifecycle()
    files = _file_lifecycle()
    memory = _memory_cleanup()
    event_log = _event_log()
    if failure == "event_log":
        event_log.delete_room.side_effect = RuntimeError("event log down")
    elif failure == "memory":
        memory.delete_room_memory.return_value = False
    elif failure == "files":
        files.delete_for_room.side_effect = RuntimeError("file cleanup failed")
    else:
        room.cleanup_room_owned_data.side_effect = RuntimeError("owned cleanup failed")

    response = await _service(
        room=room, files=files, memory=memory, event_log=event_log
    ).delete_room_by_room_id("room-1", requesting_user_id="owner")

    assert response.success is False
    assert response.status_code == 500
    assert response.error == "Room cleanup is incomplete and will be retried"
    assert [call.args[2] for call in files.set_deletion_phase.await_args_list] == [
        "cleaning"
    ]
    room.delete_room.assert_not_awaited()
    # Cleanup attempts are intentionally independent so recovery can resume safely.
    files.delete_for_room.assert_awaited_once()
    room.cleanup_room_owned_data.assert_awaited_once_with("room-1")


async def test_final_room_delete_failure_preserves_finalizing_error():
    room = _room_lifecycle(delete=False)
    files = _file_lifecycle()

    response = await _service(room=room, files=files).delete_room_by_room_id(
        "room-1", requesting_user_id="owner"
    )

    assert response.success is False
    assert response.status_code == 500
    assert response.error == "Failed to finalize room deletion"
    assert [call.args[2] for call in files.set_deletion_phase.await_args_list] == [
        "cleaning",
        "finalizing",
    ]


async def test_chat_delete_is_thin_delegate_and_missing_binding_fails_fast():
    source = inspect.getsource(ChatService.delete_room)
    runtime = ChatService()

    assert "_require_room_deletion" in source
    assert "begin_room_deletion" not in source
    assert "cleanup_room_owned_data" not in source
    with pytest.raises(RuntimeError, match="room deletion service"):
        await runtime.delete_room("room-1", requesting_user_id="owner")

    service = SimpleNamespace(delete_room_by_room_id=AsyncMock(return_value="done"))
    runtime.bind_room_deletion(service)
    assert await runtime.delete_room("room-1", requesting_user_id="owner") == "done"
    service.delete_room_by_room_id.assert_awaited_once_with(
        "room-1", requesting_user_id="owner"
    )


def test_deletion_service_uses_only_narrow_ports_and_container_wires_them():
    service_source = Path("conversation/deletion.py").read_text()
    container_source = Path("container.py").read_text()

    assert "ConversationRuntime" not in service_source
    assert "ConversationFacade" not in service_source
    assert "RoomFiles" not in service_source
    assert "runtime_store" not in service_source
    assert set(RoomDeletionLifecycle.__dict__) >= {
        "get_room_owner",
        "cleanup_room_owned_data",
        "delete_room",
        "delete_room_in_deletion",
    }
    assert set(RoomFileDeletionLifecycle.__dict__) >= {
        "begin_room_deletion",
        "wait_for_room_writes",
        "set_deletion_phase",
        "delete_for_room",
        "delete_room_state",
    }
    assert "RoomDeletionService(" in container_source
    assert "chat_service.bind_room_deletion(room_deletion)" in container_source
    assert "file_storage.bind_stale_room_deletion(room_deletion)" in container_source
    for method in (
        "get_room_owner",
        "cleanup_room_owned_data",
        "delete_room",
        "delete_room_in_deletion",
        "begin_room_deletion",
        "wait_for_room_writes",
        "set_deletion_phase",
        "delete_for_room",
        "delete_room_state",
    ):
        assert f"{method}=" in container_source
    assert "event_log=_room_event_store" in container_source


def test_room_deletion_extraction_does_not_add_import_cycle():  # noqa: C901
    package_roots = {
        path.name
        for path in Path(".").iterdir()
        if path.is_dir() and (path / "__init__.py").exists()
    }
    graph = {root: set() for root in package_roots}
    for root in package_roots:
        for path in Path(root).rglob("*.py"):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                modules: list[str] = []
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules = [node.module]
                graph[root].update(
                    module.split(".", 1)[0]
                    for module in modules
                    if module.split(".", 1)[0] in package_roots
                    and module.split(".", 1)[0] != root
                )

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str, trail: tuple[str, ...]) -> None:
        if node in visiting:
            raise AssertionError("package import cycle: " + " -> ".join((*trail, node)))
        if node in visited:
            return
        visiting.add(node)
        for dependency in graph[node]:
            visit(dependency, (*trail, node))
        visiting.remove(node)
        visited.add(node)

    for root in graph:
        visit(root, ())


# -- A Session container ------------------------------------------------------


def _container_service(*, owner: str | None, epoch_store, files=None, room=None):
    epoch_cleanup = SimpleNamespace(delete_by_epoch=AsyncMock(return_value=1))
    event_log = _event_log()
    service = RoomDeletionService(
        room_lifecycle=room or _room_lifecycle(owner=owner),
        file_lifecycle=files or _file_lifecycle(),
        memory_cleanup=_memory_cleanup(),
        epoch_store=epoch_store,
        orchestrator_epoch_cleanup=epoch_cleanup,
        event_log=event_log,
    )
    return service, epoch_cleanup, event_log


async def test_a_session_container_that_exists_is_deleted_as_any_room():
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    room = _room_lifecycle(owner="owner")
    service, epoch_cleanup, event_log = _container_service(
        owner="owner", epoch_store=epoch_store, room=room
    )

    assert await service.delete_container("room-1", deletion_id="session:s-1")

    room.delete_room.assert_awaited_once_with("room-1", "owner")
    epoch_cleanup.delete_by_epoch.assert_awaited_once_with("room-1", 1)
    event_log.delete_room.assert_awaited_once_with("room-1")
    # The room's own deletion id fences the epoch, not the session's.
    assert (await epoch_store.read("room-1")).deletion_id == "deletion-1"


async def test_a_session_container_whose_deletion_fails_is_not_done():
    files = _file_lifecycle(drained=False)
    service, _cleanup, _log = _container_service(
        owner="owner", epoch_store=InMemoryRoomEpochStore(), files=files
    )

    assert not await service.delete_container("room-1", deletion_id="session:s-1")


async def test_a_removed_container_with_an_active_epoch_is_fenced_then_cleaned():
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    files = _file_lifecycle()
    service, epoch_cleanup, event_log = _container_service(
        owner=None, epoch_store=epoch_store, files=files
    )

    assert await service.delete_container("room-1", deletion_id="session:s-1")
    # A retry replays the same deactivation.
    assert await service.delete_container("room-1", deletion_id="session:s-1")

    tombstone = await epoch_store.read("room-1")
    assert tombstone.active is False
    assert tombstone.deletion_id == "session:s-1"
    assert epoch_cleanup.delete_by_epoch.await_args_list[0].args == ("room-1", 1)
    event_log.delete_room.assert_awaited_with("room-1")
    files.begin_room_deletion.assert_not_awaited()


async def test_a_removed_container_with_an_inactive_epoch_keeps_its_tombstone():
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    await epoch_store.deactivate("room-1", 1, "deletion-9", deactivated_at=NOW)
    service, epoch_cleanup, event_log = _container_service(
        owner=None, epoch_store=epoch_store
    )

    assert await service.delete_container("room-1", deletion_id="session:s-1")

    assert (await epoch_store.read("room-1")).deletion_id == "deletion-9"
    epoch_cleanup.delete_by_epoch.assert_awaited_once_with("room-1", 1)
    event_log.delete_room.assert_awaited_once_with("room-1")


async def test_a_removed_container_without_an_epoch_row_deletes_its_event_log():
    service, epoch_cleanup, event_log = _container_service(
        owner=None, epoch_store=InMemoryRoomEpochStore()
    )

    assert await service.delete_container("room-1", deletion_id="session:s-1")

    epoch_cleanup.delete_by_epoch.assert_not_awaited()
    event_log.delete_room.assert_awaited_once_with("room-1")


@pytest.mark.parametrize("failure", ["read", "cleanup", "event_log"])
async def test_a_removed_container_whose_cleanup_fails_is_not_done(failure):
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    service, epoch_cleanup, event_log = _container_service(
        owner=None, epoch_store=epoch_store
    )
    if failure == "read":
        epoch_store.read = AsyncMock(side_effect=RuntimeError("down"))
    elif failure == "cleanup":
        epoch_cleanup.delete_by_epoch.side_effect = RuntimeError("down")
    else:
        event_log.delete_room.side_effect = RuntimeError("down")

    assert not await service.delete_container("room-1", deletion_id="session:s-1")


# -- Stale chat-room deletion recovery ----------------------------------------


class _RecoveryDocCollection:
    """In-memory collection supporting DAL and raw-collection delete/find shapes."""

    def __init__(self, docs: list[dict] | None = None) -> None:
        self.docs: list[dict] = list(docs or [])
        self.raw_collection = self

    @staticmethod
    def _get(doc: dict, dotted_key: str):
        cur = doc
        for part in dotted_key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur

    @classmethod
    def _match_value(cls, actual, expected) -> bool:
        if isinstance(expected, dict):
            if "$lt" in expected:
                return actual is not None and actual < expected["$lt"]
            if "$lte" in expected:
                return actual is not None and actual <= expected["$lte"]
            if "$gt" in expected:
                return actual is not None and actual > expected["$gt"]
            if "$gte" in expected:
                return actual is not None and actual >= expected["$gte"]
            if "$in" in expected:
                return actual in expected["$in"]
            if "$exists" in expected:
                return (actual is not None) is bool(expected["$exists"])
            if "$elemMatch" in expected:
                return any(
                    cls._matches(item, expected["$elemMatch"])
                    for item in (actual or [])
                    if isinstance(item, dict)
                )
        return actual == expected

    @classmethod
    def _matches(cls, doc: dict, query: dict) -> bool:
        for key, expected in query.items():
            if key == "$or":
                if not any(cls._matches(doc, branch) for branch in expected):
                    return False
                continue
            actual = doc.get(key) if key in doc else cls._get(doc, key)
            if not cls._match_value(actual, expected):
                return False
        return True

    async def find_one(self, query: dict, **_kwargs):
        for doc in self.docs:
            if self._matches(doc, query):
                return dict(doc)
        return None

    def find(self, query: dict, **_kwargs):
        matched = [dict(doc) for doc in self.docs if self._matches(doc, query)]

        class _DualCursor:
            def __await__(self):
                async def _list():
                    return matched

                return _list().__await__()

            def __aiter__(self):
                self._it = iter(matched)
                return self

            async def __anext__(self):
                try:
                    return next(self._it)
                except StopIteration as exc:
                    raise StopAsyncIteration from exc

        return _DualCursor()

    async def update_one(self, query: dict, update: dict, **_kwargs):
        for doc in self.docs:
            if not self._matches(doc, query):
                continue
            for key, val in update.get("$set", {}).items():
                doc[key] = val
            for key, val in update.get("$inc", {}).items():
                doc[key] = doc.get(key, 0) + val
            for key, spec in update.get("$pull", {}).items():
                doc[key] = [
                    item
                    for item in doc.get(key, [])
                    if not (isinstance(item, dict) and self._matches(item, spec))
                ]
            return True
        return False

    async def delete_one(self, query: dict):
        for idx, doc in enumerate(self.docs):
            if self._matches(doc, query):
                self.docs.pop(idx)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    def __bool__(self) -> bool:
        return True

    async def delete_many(self, query: dict):
        before = len(self.docs)
        self.docs = [doc for doc in self.docs if not self._matches(doc, query)]
        return _DeletedCount(before - len(self.docs))

    async def count(self, query: dict) -> int:
        return sum(1 for doc in self.docs if self._matches(doc, query))


class _DeletedCount(int):
    @property
    def deleted_count(self) -> int:
        return int(self)


class _RecoveryMongo:
    def __init__(self) -> None:
        self.collections: dict[str, _RecoveryDocCollection] = {}

    def collection(self, name: str) -> _RecoveryDocCollection:
        if name not in self.collections:
            self.collections[name] = _RecoveryDocCollection()
        return self.collections[name]


def _seed_chat_room_state(mongo: _RecoveryMongo) -> None:
    mongo.collection("rooms").docs.extend(
        [
            {
                "room_id": "room-1",
                "room_owner_id": "owner",
                "lifecycle_state": "active",
            },
            {
                "room_id": "room-other",
                "room_owner_id": "owner",
                "lifecycle_state": "active",
            },
        ]
    )
    for name in (
        "room_user_messages",
        "room_agent_messages",
        "room_quotes",
        "room_memories",
        "conversation_content",
        "hitl_requests",
        "hitl_interactions",
        "hitl_resume_commands",
    ):
        mongo.collection(name).docs.extend(
            [{"room_id": "room-1"}, {"room_id": "room-other"}]
        )
    for name in (
        "orchestrator_agent_tool_bindings",
        "orchestrator_agent_calls",
        "orchestrator_a2a_observations",
        "orchestrator_a2a_observation_conflicts",
        "orchestrator_run_events",
    ):
        mongo.collection(name).docs.extend(
            [
                {"room_id": "room-1", "room_epoch": 1},
                {"room_id": "room-other", "room_epoch": 1},
            ]
        )
    mongo.collection("orchestrator_hitl_interactions").docs.extend(
        [
            {"route": {"room_id": "room-1", "room_epoch": 1}},
            {"route": {"room_id": "room-other", "room_epoch": 1}},
        ]
    )
    mongo.collection("orchestrator_runs").docs.extend(
        [
            {"run_id": "run-1", "room_id": "room-1", "request": {"room_epoch": 1}},
            {
                "run_id": "run-other",
                "room_id": "room-other",
                "request": {"room_epoch": 1},
            },
        ]
    )
    mongo.collection("orchestrator_recovery_leases").docs.extend(
        [{"run_id": "run-1"}, {"run_id": "run-other"}]
    )
    mongo.collection("room_events").docs.extend(
        [{"room_id": "room-1", "room_seq": 1}, {"room_id": "room-other", "room_seq": 1}]
    )
    mongo.collection("room_event_seq").docs.extend(
        [{"_id": "room-1", "seq": 1}, {"_id": "room-other", "seq": 1}]
    )
    mongo.collection("room_files").docs.extend(
        [
            {
                "file_id": "f" * 32,
                "room_id": "room-1",
                "owner_id": "owner",
                "source": "user_upload",
                "status": "ready",
                "version": 1,
                "reference_claims": [{"message_id": "m1", "state": "committed"}],
                "created_at": NOW,
                "updated_at": NOW,
            },
            {
                "file_id": "e" * 32,
                "room_id": "room-other",
                "owner_id": "owner",
                "source": "user_upload",
                "status": "ready",
                "version": 1,
                "reference_claims": [{"message_id": "m2", "state": "committed"}],
                "created_at": NOW,
                "updated_at": NOW,
            },
        ]
    )


def _build_recovery_rig(mongo: _RecoveryMongo, *, now_ref: list):
    from approval.repository import HITLLifecycleStore, HITLRequestStore
    from context_memory.repository import (
        ContentStorageMongoRepository,
        MemoryMongoRepository,
    )
    from conversation.repository import (
        MessageMongoRepository,
        RoomMongoRepository,
        RoomQuoteMongoRepository,
    )
    from delivery.room_events import MongoRoomEventStore
    from execution.repository.orchestrator.epoch_bindings import (
        EpochScopedOrchestratorCleanup,
    )
    from execution.repository.orchestrator.event_store import (
        MongoOrchestratorEventStore,
    )
    from execution.repository.orchestrator.hitl import MongoHITLApplicationStore
    from execution.repository.orchestrator.stores import (
        MongoAgentCallLedgerStore,
        MongoAgentToolBindingStore,
        MongoObservationConflictStore,
        MongoObservationInboxStore,
    )
    from room_files import RoomFiles
    from tests.fakes.room_files import MemoryFileContentStore

    room_repo = RoomMongoRepository(mongo)
    msg_repo = MessageMongoRepository(mongo)
    quote_repo = RoomQuoteMongoRepository(mongo)
    mem_repo = MemoryMongoRepository(mongo=mongo)
    content_repo = ContentStorageMongoRepository(mongo=mongo)
    hitl_store = HITLRequestStore(
        hitl_requests=mongo.collection("hitl_requests"), message_writer=object()
    )
    hitl_lifecycle = HITLLifecycleStore(
        interactions=mongo.collection("hitl_interactions"),
        resume_commands=mongo.collection("hitl_resume_commands"),
        hitl_requests=mongo.collection("hitl_requests"),
    )
    content_bytes = MemoryFileContentStore()
    files = RoomFiles(
        metadata=mongo.collection("room_files"),
        content=content_bytes,
        room_lifecycle=room_repo,
        lease_writes=True,
        now=lambda: now_ref[0],
    )
    real_wait = files._leases.wait_until_drained
    files._leases.wait_until_drained = lambda cid: real_wait(cid, timeout_seconds=0.05)
    files.bind_room_state_owners(
        (msg_repo, quote_repo, mem_repo, content_repo, hitl_store, hitl_lifecycle)
    )
    epoch_store = InMemoryRoomEpochStore()
    orchestrator_cleanup = EpochScopedOrchestratorCleanup(
        bindings=MongoAgentToolBindingStore(
            mongo.collection("orchestrator_agent_tool_bindings").raw_collection
        ),
        calls=MongoAgentCallLedgerStore(
            mongo.collection("orchestrator_agent_calls").raw_collection
        ),
        observations=MongoObservationInboxStore(
            mongo.collection("orchestrator_a2a_observations").raw_collection
        ),
        conflicts=MongoObservationConflictStore(
            mongo.collection("orchestrator_a2a_observation_conflicts").raw_collection
        ),
        runs=mongo.collection("orchestrator_runs").raw_collection,
        run_events=MongoOrchestratorEventStore(
            mongo.collection("orchestrator_run_events").raw_collection
        ),
        hitl_interactions=MongoHITLApplicationStore(
            mongo.collection("orchestrator_hitl_interactions").raw_collection
        ),
        recovery_leases=mongo.collection("orchestrator_recovery_leases").raw_collection,
    )
    event_log = MongoRoomEventStore(mongo=mongo)

    async def get_room_owner(cid: str) -> str | None:
        doc = await mongo.collection("rooms").find_one({"room_id": cid})
        return str(doc["room_owner_id"]) if doc and doc.get("room_owner_id") else None

    async def cleanup_owned(cid: str):
        res = await msg_repo.delete_for_room(cid)
        res["quotes"] = await quote_repo.delete_for_room(cid)
        return res

    async def delete_room_doc(cid: str, owner_id: str) -> bool:
        deleted = await mongo.collection("rooms").delete_one(
            {"room_id": cid, "room_owner_id": owner_id}
        )
        return bool(deleted.deleted_count)

    async def delete_in_deletion(cid: str, deletion_id: str) -> bool:
        deleted = await room_repo.delete_room_in_deletion(cid, deletion_id)
        return bool(getattr(deleted, "deleted_count", deleted))

    service = RoomDeletionService(
        room_lifecycle=SimpleNamespace(
            get_room_owner=get_room_owner,
            cleanup_room_owned_data=cleanup_owned,
            delete_room=delete_room_doc,
            delete_room_in_deletion=delete_in_deletion,
        ),
        file_lifecycle=SimpleNamespace(
            begin_room_deletion=files.begin_room_deletion,
            wait_for_room_writes=files.wait_for_room_writes,
            set_deletion_phase=files.set_deletion_phase,
            delete_for_room=files.delete_for_room,
            delete_room_state=files.delete_room_state,
        ),
        memory_cleanup=SimpleNamespace(delete_room_memory=mem_repo.delete_room_state),
        event_log=event_log,
        epoch_store=epoch_store,
        orchestrator_epoch_cleanup=orchestrator_cleanup,
    )
    files.bind_stale_room_deletion(service)
    return files, service, epoch_store


@pytest.mark.parametrize("interruption", ["writes", "epoch", "cleanup"])
async def test_stale_chat_room_deletion_recovery_cleans_all_data_and_keeps_epoch_row(
    interruption: str,
):
    from datetime import timedelta

    now_ref = [NOW]
    mongo = _RecoveryMongo()
    _seed_chat_room_state(mongo)
    files, service, epoch_store = _build_recovery_rig(mongo, now_ref=now_ref)
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    await epoch_store.activate("room-other", "create-other", activated_at=NOW)

    if interruption == "writes":
        mongo.collection("rooms").docs[0]["write_leases"] = [
            {
                "lease_id": "lease-1",
                "owner": "upload",
                "acquired_at": NOW,
                "expires_at": NOW + timedelta(minutes=2),
            }
        ]
        initial = await service.delete_room_by_room_id(
            "room-1", requesting_user_id="owner"
        )
        assert initial.status_code == 409
        assert initial.error == "Room still has active writes"
        assert (await epoch_store.read("room-1")).active is True
    elif interruption == "epoch":
        real_deactivate = epoch_store.deactivate
        epoch_store.deactivate = AsyncMock(return_value=("conflict", None))
        initial = await service.delete_room_by_room_id(
            "room-1", requesting_user_id="owner"
        )
        assert initial.status_code == 409
        assert initial.error == "Room epoch deactivation failed"
        assert (await epoch_store.read("room-1")).active is True
        epoch_store.deactivate = real_deactivate
    else:
        real_event_delete = service._event_log.delete_room
        service._event_log = SimpleNamespace(
            delete_room=AsyncMock(
                side_effect=RuntimeError("transient event-log outage")
            )
        )
        initial = await service.delete_room_by_room_id(
            "room-1", requesting_user_id="owner"
        )
        assert initial.status_code == 500
        assert initial.error == "Room cleanup is incomplete and will be retried"
        assert (await epoch_store.read("room-1")).active is False
        service._event_log = SimpleNamespace(delete_room=real_event_delete)

    stale_doc = await mongo.collection("rooms").find_one({"room_id": "room-1"})
    assert stale_doc is not None
    assert stale_doc["lifecycle_state"] == "deleting"
    deletion_id = stale_doc["deletion_id"]

    # Advance past the 5-minute stale-deletion cutoff (also expiring any held lease).
    now_ref[0] = NOW + timedelta(minutes=6)
    recovered = await files.recover()
    assert recovered == 1

    # Room document for room-1 is gone; room-other remains intact.
    assert await mongo.collection("rooms").find_one({"room_id": "room-1"}) is None
    assert (
        await mongo.collection("rooms").find_one({"room_id": "room-other"}) is not None
    )

    for name in (
        "room_files",
        "room_user_messages",
        "room_agent_messages",
        "room_quotes",
        "room_memories",
        "conversation_content",
        "hitl_requests",
        "hitl_interactions",
        "hitl_resume_commands",
        "orchestrator_agent_tool_bindings",
        "orchestrator_agent_calls",
        "orchestrator_a2a_observations",
        "orchestrator_a2a_observation_conflicts",
        "orchestrator_run_events",
        "orchestrator_runs",
        "room_events",
    ):
        remaining = [
            d for d in mongo.collection(name).docs if d.get("room_id") == "room-1"
        ]
        assert remaining == [], f"leftover rows in {name}: {remaining}"
        assert len(mongo.collection(name).docs) == 1, f"touched other room in {name}"

    assert [
        d
        for d in mongo.collection("orchestrator_hitl_interactions").docs
        if d.get("route", {}).get("room_id") == "room-1"
    ] == []
    assert len(mongo.collection("orchestrator_hitl_interactions").docs) == 1

    assert [
        d
        for d in mongo.collection("orchestrator_recovery_leases").docs
        if d.get("run_id") == "run-1"
    ] == []
    assert mongo.collection("orchestrator_recovery_leases").docs == [
        {"run_id": "run-other"}
    ]

    assert [
        d for d in mongo.collection("room_event_seq").docs if d.get("_id") == "room-1"
    ] == []
    assert mongo.collection("room_event_seq").docs == [{"_id": "room-other", "seq": 1}]

    # The epoch tombstone row for room-1 outlives the room document.
    tombstone = await epoch_store.read("room-1")
    assert tombstone is not None
    assert tombstone.active is False
    assert tombstone.epoch == 1
    assert tombstone.deletion_id == deletion_id
