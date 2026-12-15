"""A ``passthrough`` Run's hosted session is keyed by its Run and lives one pass.

Model-loop profiles keep one hosted session per Room. A ``passthrough`` Run
(a Session step) gets its own session, keyed by its Run id, which the host
drops when the last pass on it ends, whether the Run settled or suspended. It skips the
Room context load, which a ``passthrough`` Run never reads.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import container
from common.dto import CancellationAck, ExecutionRequest
from execution import orchestrator_routing
from execution.adapters.session_host import RoomSessionHost
from execution.orchestrator.a2a_runtime.errors import RecoverableAdapterError
from execution.orchestrator.models import FrozenToolCatalogSnapshot
from execution.orchestrator.session import DefaultRunFactory, SessionConflict
from execution.orchestrator_routing import DualRuntimeRouter, _PreparedRunFactory
from tests.orchestrator_harness.a2a_in_memory import InMemoryRoomEpochStore
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_passthrough import (
    AGENT,
    AgentRuntime,
    _final_text,
    answer,
    make_passthrough_run,
    passthrough_profile,
)
from tests.test_orchestrator_session_host import (
    BlockingAgent,
    CancellationAwareBlockingModelRuntime,
    _host,
    _step_host,
)

from ._orchestrator_helpers import (
    NOW,
    make_run,
    profile,
    user_message,
)


@pytest.fixture
def catalog() -> FrozenToolCatalogSnapshot:
    return FrozenToolCatalogSnapshot(catalog_id="catalog-1", entries=[], created_at=NOW)


async def _session_args(catalog: FrozenToolCatalogSnapshot) -> dict[str, Any]:
    return {
        "conversation_id": "room-1",
        "profile": profile(),
        "candidate_scope": make_run().candidate_scope,
        "requesting_subject_id": "user-1",
        "frozen_catalog": catalog,
    }


# -- The host -----------------------------------------------------------------


async def test_a_run_keyed_session_does_not_take_the_rooms_place(catalog):
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _host(run_store=InMemoryOrchestratorRunStore(), epoch_store=epoch_store)

    first = await host.create_session(
        **await _session_args(catalog), session_key="run-1"
    )
    second = await host.create_session(
        **await _session_args(catalog), session_key="run-2"
    )
    room = await host.create_session(**await _session_args(catalog))

    assert host.get_session("run-1") is first
    assert host.get_session("run-2") is second
    assert host.get_session("room-1") is room
    host.drop_session("run-1")
    assert host.get_session("run-1") is None
    assert host.get_session("run-2") is second
    assert host.get_session("room-1") is room
    # The lease owner stays per Room; leases are filtered per Run.
    assert first.config.session_id == room.config.session_id == "room:room-1:epoch:1"


async def test_a_run_keyed_session_refuses_a_second_session_under_its_key(catalog):
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _host(run_store=InMemoryOrchestratorRunStore(), epoch_store=epoch_store)
    await host.create_session(**await _session_args(catalog), session_key="run-1")

    with pytest.raises(SessionConflict, match="already active"):
        await host.create_session(**await _session_args(catalog), session_key="run-1")


async def _one_pass_host(catalog, monkeypatch, *, session_key: str | None):
    """A host whose session's passes are driven by the test."""
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _host(run_store=InMemoryOrchestratorRunStore(), epoch_store=epoch_store)
    session = await host.create_session(
        **await _session_args(catalog), session_key=session_key
    )

    async def direct(_session, work):
        return await work

    monkeypatch.setattr(host, "_await_recoverable", direct)
    return host, session


async def test_a_run_keyed_session_is_dropped_when_its_pass_ends(catalog, monkeypatch):
    host, session = await _one_pass_host(catalog, monkeypatch, session_key="run-1")
    monkeypatch.setattr(session, "prompt", AsyncMock(return_value="suspended"))

    assert await host.prompt("run-1", user_message()) == "suspended"

    assert host.get_session("run-1") is None


async def test_a_run_keyed_session_is_dropped_when_its_pass_raises(
    catalog, monkeypatch
):
    host, session = await _one_pass_host(catalog, monkeypatch, session_key="run-1")
    monkeypatch.setattr(session, "prompt", AsyncMock(side_effect=RuntimeError("x")))

    with pytest.raises(RuntimeError):
        await host.prompt("run-1", user_message())

    assert host.get_session("run-1") is None


async def test_an_answer_pass_keeps_a_run_keyed_session_until_it_ends(
    catalog, monkeypatch
):
    host, session = await _one_pass_host(catalog, monkeypatch, session_key="run-1")
    first_done = asyncio.Event()
    answer_done = asyncio.Event()

    async def prompt(*_args, **_kwargs):
        await first_done.wait()
        return "suspended"

    async def observe_tool(_observation):
        await answer_done.wait()
        return "answered"

    monkeypatch.setattr(session, "prompt", prompt)
    monkeypatch.setattr(session, "observe_tool", observe_tool)
    monkeypatch.setattr(session, "owns_run", lambda run_id: run_id == "run-1")
    signals: list[str] = []

    async def signal_interrupt(run_id, command_id):
        signals.append(command_id)

    monkeypatch.setattr(session, "signal_interrupt", signal_interrupt)
    first = asyncio.create_task(host.prompt("run-1", user_message()))
    await asyncio.sleep(0)
    # The answer arrives while the first pass is still emitting its end.
    answer = asyncio.create_task(host.observe_tool("run-1", "observation"))
    await asyncio.sleep(0)
    first_done.set()
    assert await first == "suspended"

    # The answer pass still runs on a registered session: cancel reaches it.
    assert host.get_session("run-1") is session
    run = SimpleNamespace(run_id="run-1", conversation_id="room-1")
    await host.signal_run_cancellation(run, "cmd-1")
    assert signals == ["cmd-1"]

    answer_done.set()
    assert await answer == "answered"
    assert host.get_session("run-1") is None


async def test_a_room_keyed_session_stays_after_its_pass(catalog, monkeypatch):
    host, session = await _one_pass_host(catalog, monkeypatch, session_key=None)
    monkeypatch.setattr(session, "prompt", AsyncMock(return_value="done"))

    await host.prompt("room-1", user_message())

    assert host.get_session("room-1") is session


async def test_interrupt_finds_a_run_keyed_session(catalog):
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _host(run_store=InMemoryOrchestratorRunStore(), epoch_store=epoch_store)
    calls: list[tuple[str, str]] = []

    class Hosted:
        def owns_run(self, run_id: str) -> bool:
            return run_id == "run-1"

        async def interrupt(self, run_id: str, command_id: str) -> bool:
            calls.append((run_id, command_id))
            return False

    host._sessions["run-1"] = Hosted()  # type: ignore[assignment]
    run = SimpleNamespace(run_id="run-1", conversation_id="room-1")

    assert await host.interrupt_run(run, "cmd-1") is False
    assert calls == [("run-1", "cmd-1")]


async def test_cancel_reaches_a_run_keyed_session_during_its_live_pass(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    blocking = CancellationAwareBlockingModelRuntime()
    events: list[Any] = []

    async def listener(event):
        events.append(event)

    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=blocking,
        listener=listener,
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        **await _session_args(catalog),
        session_key="run-fixed",
        run_factory=_PreparedRunFactory("run-fixed", DefaultRunFactory()),
    )

    class CancellationCoordinator:
        async def cancel_run(
            self, run_id, *, reason, deletion_id=None, notify_remote=False
        ):
            return {f"call:{run_id}": "canceled"}

    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            run_store=run_store,
            session_host=host,
            cancellation_coordinator=CancellationCoordinator(),
        )
    )
    prompt_task = asyncio.create_task(
        host.prompt("run-fixed", user_message(), client_request_id="request-1")
    )
    await blocking.started.wait()

    ack = await router.route_cancellation_by_user_message(
        "user-1", reason="user:user-1"
    )
    # The signal reached the live pass, so the prompt returns.
    result = await asyncio.wait_for(prompt_task, timeout=5)

    assert ack == CancellationAck(
        status="canceled", cancellation_applied=True, reconciled=True
    )
    assert result.outcome == "cancellation_pending"
    assert run_store.runs["run-fixed"].status == "canceled"
    assert host.get_session("run-fixed") is None


def _answer_runtime(sessions: dict[str, Any]) -> SimpleNamespace:
    host = SimpleNamespace(
        get_session=sessions.get,
        observe_tool=AsyncMock(return_value="observed"),
    )
    sink = SimpleNamespace(deliver=AsyncMock(return_value="delivered"))
    return SimpleNamespace(session_host=host, observation_sink=sink)


def _owning(run_id: str) -> SimpleNamespace:
    return SimpleNamespace(owns_run=lambda candidate: candidate == run_id)


async def test_an_answer_during_a_live_passthrough_pass_goes_to_its_session():
    runtime = _answer_runtime({"run-1": _owning("run-1")})
    run = SimpleNamespace(run_id="run-1", conversation_id="room-1")

    result = await container._deliver_run_level_answer(runtime, run, "observation")

    # It reaches the live session, which refuses an answer while a pass runs.
    assert result == "observed"
    runtime.session_host.observe_tool.assert_awaited_once_with("run-1", "observation")
    runtime.observation_sink.deliver.assert_not_awaited()


async def test_an_answer_to_a_room_keyed_run_still_goes_to_the_rooms_session():
    runtime = _answer_runtime({"room-1": _owning("run-1")})
    run = SimpleNamespace(run_id="run-1", conversation_id="room-1")

    assert await container._deliver_run_level_answer(runtime, run, "o") == "observed"
    runtime.session_host.observe_tool.assert_awaited_once_with("room-1", "o")


async def test_an_answer_to_a_passthrough_run_after_its_pass_goes_through_the_sink():
    runtime = _answer_runtime({"room-1": _owning("run-other")})
    run = SimpleNamespace(run_id="run-1", conversation_id="room-1")

    result = await container._deliver_run_level_answer(runtime, run, "observation")

    assert result == "delivered"
    runtime.observation_sink.deliver.assert_awaited_once_with("run-1", "observation")


# -- The router -----------------------------------------------------------------


def _request(**values: Any) -> ExecutionRequest:
    return ExecutionRequest(
        **values,
        conversation_id="room-1",
        sender_id="user-1",
        client_request_id="cr-1",
        message={
            "room_id": "room-1",
            "message_id": "",
            "message_type": "user",
            "message_content": {"message_text": "hi"},
        },
    )


class RecordingHost:
    """The router's view of the session host, recording every call."""

    def __init__(self, *, active_room_session: bool = False) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.created: list[dict[str, Any]] = []
        self.prompt_error: Exception | None = None
        self.prompt_result = SimpleNamespace(run=SimpleNamespace(run_id="run-x"))
        self._room_session = (
            SimpleNamespace(has_active_run=AsyncMock(return_value=False))
            if active_room_session
            else None
        )

    def get_session(self, key: str):
        self.calls.append(("get", key))
        return self._room_session

    async def create_session(self, **kwargs: Any):
        self.calls.append(("create", kwargs.get("session_key")))
        self.created.append(kwargs)

    def drop_session(self, key: str) -> None:
        self.calls.append(("drop", key))

    async def prompt(self, key: str, message, *, client_request_id=None):
        self.calls.append(("prompt", key))
        self.prompted = message
        if self.prompt_error is not None:
            raise self.prompt_error
        return self.prompt_result


def _router(
    monkeypatch: pytest.MonkeyPatch,
    host: RecordingHost,
    *,
    profile_id: str,
    resolved_profile: Any | None = None,
) -> tuple[DualRuntimeRouter, AsyncMock]:
    prepare = AsyncMock(return_value=SimpleNamespace(snapshot=object()))
    runtime = SimpleNamespace(
        session_host=host,
        epoch_store=SimpleNamespace(
            read_active=AsyncMock(return_value=SimpleNamespace(epoch=1))
        ),
        catalog_assembler=SimpleNamespace(prepare=prepare),
    )
    router = DualRuntimeRouter(runtime=runtime)
    envelope = SimpleNamespace(
        requesting_subject_id="user-1",
        candidate_agent_ids=["agent-1"],
        scope_source="mention",
        group_id=None,
        message_text="hi",
        attachments=[],
        addressed_agents=[],
        model_text=None,
        attachment_texts=[],
    )
    monkeypatch.setattr(
        router,
        "_resolve_envelope_and_profile",
        AsyncMock(
            return_value=(
                envelope,
                resolved_profile or SimpleNamespace(profile_id=profile_id),
            )
        ),
    )
    monkeypatch.setattr(
        orchestrator_routing,
        "_build_candidate_scope",
        lambda **_: SimpleNamespace(
            agent_ids=["agent-1"],
            authorization_basis=SimpleNamespace(model_dump=lambda mode: {}),
        ),
    )
    return router, prepare


def _no_room_context(monkeypatch: pytest.MonkeyPatch, router: DualRuntimeRouter):
    async def load(*_args: Any, **_kwargs: Any):
        raise AssertionError("a passthrough Run loads no Room context")

    monkeypatch.setattr(router, "_load_room_context", load)


async def test_a_passthrough_run_gets_a_session_keyed_by_its_run(monkeypatch):
    host = RecordingHost(active_room_session=True)
    router, prepare = _router(monkeypatch, host, profile_id="passthrough")
    _no_room_context(monkeypatch, router)

    response = await router.process_room_user_message(
        _request(), message_id="msg-1", before_run_start=lambda: True
    )

    run_id = prepare.await_args.kwargs["run_id"]
    # No lookup or drop of the Room's session: it is not this Run's. The
    # host drops the Run's session when its last pass ends.
    assert host.calls == [("create", run_id), ("prompt", run_id)]
    assert response.success is True
    [created] = host.created
    assert created["conversation_id"] == "room-1"
    assert created["conversation_history"] == ()


async def test_a_passthrough_runs_prompt_and_manifest_are_unchanged(monkeypatch):
    host = RecordingHost()
    router, prepare = _router(monkeypatch, host, profile_id="passthrough")
    _no_room_context(monkeypatch, router)

    await router.process_room_user_message(
        _request(), message_id="msg-1", before_run_start=lambda: True
    )

    manifest = prepare.await_args.kwargs["resource_manifest"]
    assert manifest == orchestrator_routing._build_resource_manifest(
        source_message_id="msg-1", user_text="hi", attachments=[], earlier_refs=()
    )
    assert host.created[0]["resource_manifest"] == manifest
    assert [part.text for part in host.prompted.content] == ["hi"]
    assert host.prompted.message_id == "msg-1"


@pytest.mark.parametrize("skill_id", ["hotels", None])
async def test_a_passthrough_run_gets_the_requests_skill(monkeypatch, skill_id):
    host = RecordingHost()
    router, _prepare = _router(monkeypatch, host, profile_id="passthrough")
    _no_room_context(monkeypatch, router)

    await router.process_room_user_message(
        _request(skill_id=skill_id), message_id="msg-1", before_run_start=lambda: True
    )

    assert host.created[0]["skill_id"] == skill_id


@pytest.mark.parametrize(
    ("resolved_seconds", "time_limit_seconds", "expected"),
    [
        (300.0, 120, 120.0),
        (300.0, 900, 300.0),
        (300.0, 300, 300.0),
        (300.0, 1, 1.0),
        # Not the setting's default: the cut reads the resolved profile.
        (60.0, 120, 60.0),
        (60.0, 45, 45.0),
    ],
)
async def test_a_steps_time_limit_is_cut_to_the_resolved_profile(
    monkeypatch, resolved_seconds, time_limit_seconds, expected
):
    host = RecordingHost()
    resolved = passthrough_profile().model_copy(
        update={"deadline_seconds": resolved_seconds}
    )
    router, _prepare = _router(
        monkeypatch, host, profile_id="passthrough", resolved_profile=resolved
    )
    _no_room_context(monkeypatch, router)

    await router.process_room_user_message(
        _request(mode="passthrough", time_limit_seconds=time_limit_seconds),
        message_id="msg-1",
        before_run_start=lambda: True,
    )

    created = host.created[0]["profile"]
    assert created.deadline_seconds == expected
    assert isinstance(created.deadline_seconds, float)
    assert created.model_dump(exclude={"deadline_seconds"}) == resolved.model_dump(
        exclude={"deadline_seconds"}
    )
    # A copy: the resolved profile keeps its own deadline.
    assert resolved.deadline_seconds == resolved_seconds


async def test_a_step_without_a_time_limit_keeps_the_resolved_profile(monkeypatch):
    host = RecordingHost()
    resolved = passthrough_profile()
    router, _prepare = _router(
        monkeypatch, host, profile_id="passthrough", resolved_profile=resolved
    )
    _no_room_context(monkeypatch, router)

    await router.process_room_user_message(
        _request(mode="passthrough"), message_id="msg-1", before_run_start=lambda: True
    )

    assert host.created[0]["profile"] is resolved
    assert resolved.deadline_seconds == 300.0


async def test_a_passthrough_pass_that_raises_leaves_the_drop_to_the_host(
    monkeypatch,
):
    host = RecordingHost()
    host.prompt_error = RuntimeError("pass failed")
    router, prepare = _router(monkeypatch, host, profile_id="passthrough")
    _no_room_context(monkeypatch, router)

    with pytest.raises(RuntimeError, match="pass failed"):
        await router.process_room_user_message(
            _request(), message_id="msg-1", before_run_start=lambda: True
        )

    run_id = prepare.await_args.kwargs["run_id"]
    assert host.calls == [("create", run_id), ("prompt", run_id)]


async def test_a_passthrough_canceled_before_its_run_drops_by_the_run_key(
    monkeypatch,
):
    host = RecordingHost()
    router, prepare = _router(monkeypatch, host, profile_id="passthrough")
    _no_room_context(monkeypatch, router)

    response = await router.process_room_user_message(
        _request(), message_id="msg-1", before_run_start=lambda: False
    )

    run_id = prepare.await_args.kwargs["run_id"]
    assert host.calls == [("create", run_id), ("drop", run_id)]
    assert response.success is False


@pytest.mark.parametrize("profile_id", ["fast", "ultimate"])
async def test_a_model_loop_run_keeps_the_rooms_session(monkeypatch, profile_id):
    host = RecordingHost(active_room_session=True)
    router, _prepare = _router(monkeypatch, host, profile_id=profile_id)
    loaded: list[str] = []

    async def load(conversation_id: str, **_kwargs: Any):
        loaded.append(conversation_id)
        return orchestrator_routing.RoomContext()

    monkeypatch.setattr(router, "_load_room_context", load)

    await router.process_room_user_message(
        _request(), message_id="msg-1", before_run_start=lambda: True
    )

    # The idle Room session is replaced; the new one stays after the pass.
    assert host.calls == [
        ("get", "room-1"),
        ("drop", "room-1"),
        ("create", None),
        ("prompt", "room-1"),
    ]
    assert loaded == ["room-1"]


# -- The host forgets a Run-keyed session on every way a pass ends --------------


def _assert_forgotten(host: RoomSessionHost) -> None:
    assert host._sessions == {}
    assert host._passes == {}
    assert host._one_pass_keys == set()


async def _real_pass_host(catalog) -> tuple[RoomSessionHost, Any]:
    """A host whose passes go through the real ``_await_recoverable``."""
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _host(run_store=InMemoryOrchestratorRunStore(), epoch_store=epoch_store)
    session = await host.create_session(
        **await _session_args(catalog), session_key="run-1"
    )
    return host, session


async def test_a_cancelled_pass_forgets_its_run_keyed_session(catalog, monkeypatch):
    host, session = await _real_pass_host(catalog)
    entered = asyncio.Event()

    async def prompt(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(session, "prompt", prompt)
    task = asyncio.create_task(host.prompt("run-1", user_message()))
    await entered.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_forgotten(host)


async def test_a_recoverable_error_forgets_its_run_keyed_session(catalog, monkeypatch):
    host, session = await _real_pass_host(catalog)
    monkeypatch.setattr(
        session, "prompt", AsyncMock(side_effect=RecoverableAdapterError("store"))
    )
    schedule = AsyncMock()
    monkeypatch.setattr(session, "schedule_recovery", schedule)

    with pytest.raises(RecoverableAdapterError):
        await host.prompt("run-1", user_message())

    schedule.assert_awaited_once()
    _assert_forgotten(host)


async def test_a_pass_ending_after_its_key_was_dropped_forgets_it(catalog, monkeypatch):
    host, session = await _real_pass_host(catalog)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def prompt(*_args, **_kwargs):
        entered.set()
        await finish.wait()
        return "suspended"

    monkeypatch.setattr(session, "prompt", prompt)
    task = asyncio.create_task(host.prompt("run-1", user_message()))
    await entered.wait()

    host.drop_session("run-1")
    finish.set()

    assert await task == "suspended"
    _assert_forgotten(host)


async def test_shutdown_during_a_run_keyed_pass_forgets_its_session(catalog):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    blocking = CancellationAwareBlockingModelRuntime()
    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=blocking,
        run_factory=DefaultRunFactory(),
    )
    await host.create_session(
        **await _session_args(catalog),
        session_key="run-fixed",
        run_factory=_PreparedRunFactory("run-fixed", DefaultRunFactory()),
    )
    task = asyncio.create_task(
        host.prompt("run-fixed", user_message(), client_request_id="request-1")
    )
    await asyncio.wait_for(blocking.started.wait(), 5)

    await asyncio.wait_for(host.shutdown(), 5)
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

    assert run_store.runs["run-fixed"].status == "failed"
    _assert_forgotten(host)


async def test_a_pass_outliving_shutdown_leaves_no_run_keyed_session(
    catalog, monkeypatch
):
    host, session = await _real_pass_host(catalog)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def prompt(*_args, **_kwargs):
        entered.set()
        await finish.wait()
        return "suspended"

    monkeypatch.setattr(session, "prompt", prompt)
    task = asyncio.create_task(host.prompt("run-1", user_message()))
    await entered.wait()

    # The session has no task of its own to cancel, so its pass ends later.
    await host.shutdown()
    finish.set()

    assert await asyncio.wait_for(task, 5) == "suspended"
    _assert_forgotten(host)


# -- The router and the real host -----------------------------------------------


async def test_a_real_passthrough_pass_leaves_the_rooms_live_session_alone(
    catalog, monkeypatch
):
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    blocking = CancellationAwareBlockingModelRuntime()
    host = _host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=blocking,
        run_factory=DefaultRunFactory(),
    )
    # The Room's model-loop Run is mid-pass.
    room = await host.create_session(
        **await _session_args(catalog),
        run_factory=_PreparedRunFactory("run-room", DefaultRunFactory()),
    )
    room_pass = asyncio.create_task(
        host.prompt("room-1", user_message(), client_request_id="request-room")
    )
    await asyncio.wait_for(blocking.started.wait(), 5)

    prepare = AsyncMock(return_value=SimpleNamespace(snapshot=catalog))
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            session_host=host,
            epoch_store=epoch_store,
            catalog_assembler=SimpleNamespace(prepare=prepare),
        )
    )
    envelope = SimpleNamespace(
        requesting_subject_id="user-1",
        candidate_agent_ids=["agent-1"],
        scope_source="mention",
        group_id=None,
        message_text="hi",
        attachments=[],
        addressed_agents=[],
        model_text=None,
        attachment_texts=[],
    )
    monkeypatch.setattr(
        router,
        "_resolve_envelope_and_profile",
        AsyncMock(return_value=(envelope, passthrough_profile())),
    )
    _no_room_context(monkeypatch, router)

    response = await asyncio.wait_for(
        router.process_room_user_message(
            _request(), message_id="msg-1", before_run_start=lambda: True
        ),
        5,
    )

    run_id = prepare.await_args.kwargs["run_id"]
    assert response.success is True
    assert run_store.runs[run_id].request.user_message_id == "msg-1"
    assert host.get_session(run_id) is None
    assert host._one_pass_keys == set()
    assert host.get_session("room-1") is room
    assert await room.has_active_run()
    assert not room_pass.done()

    await host.shutdown()
    await asyncio.wait_for(asyncio.gather(room_pass, return_exceptions=True), 5)


async def test_a_passthrough_raise_before_its_prompt_drops_its_session(
    monkeypatch,
):
    host = RecordingHost()
    router, prepare = _router(monkeypatch, host, profile_id="passthrough")
    _no_room_context(monkeypatch, router)

    def before_run_start() -> bool:
        raise RuntimeError("cancel check failed")

    with pytest.raises(RuntimeError, match="cancel check failed"):
        await router.process_room_user_message(
            _request(), message_id="msg-1", before_run_start=before_run_start
        )

    run_id = prepare.await_args.kwargs["run_id"]
    assert host.calls == [("create", run_id), ("drop", run_id)]


# -- A Stop during an answer pass the observation sink delivered ---------------


@pytest.mark.parametrize("late", ["result", "suspension"])
async def test_a_stop_during_a_sink_answer_pass_ends_the_run_and_leaves_it_alone(
    late,
):
    from execution.orchestrator.a2a_runtime.observations import (
        RunAddressedToolObservationSink,
    )
    from execution.orchestrator.kernel import held_call_answer_observation
    from tests._orchestrator_helpers import NeverCancelled
    from tests.test_ended_run_late_writes import _Blocking, _cancel
    from tests.test_orchestrator_passthrough import AGENT, answer, waiting
    from tests.test_orchestrator_rule_ask import passthrough

    kernel, store, runtime, _port, room, run_id = await passthrough()
    runtime.answers[AGENT] = [answer("Done.") if late == "result" else waiting()]
    held = await kernel.run(run_id, signal=NeverCancelled(), lifecycle=room.lifecycle)
    assert held.outcome == "awaiting_user"
    call_id = held.run.tool_batches[0].entries[0].call_id
    blocking = _Blocking(runtime)
    # The owner's approval starts the next pass through the sink, as a
    # passthrough answer does once the first pass has ended and its hosted
    # session is gone.
    sink = RunAddressedToolObservationSink(
        run_store=store,
        kernel_factory=lambda _run: kernel,
        signal_factory=NeverCancelled,
        lifecycle_factory=lambda _run: room.lifecycle,
    )
    task = asyncio.create_task(
        sink.deliver(
            run_id, held_call_answer_observation(run_id, call_id, "Approve", NOW)
        )
    )
    await asyncio.wait_for(blocking.entered.wait(), 5)

    # The Stop records the cancel and settles the Run through the kernel's
    # terminalizer while the Agent call is still out. (The call's own close
    # and the dispatch heartbeat are covered by the cancellation tests.)
    settled = await _cancel(kernel, store, room, run_id)
    assert settled.status == "canceled"
    assert settled.cancellation_cause == "user_requested"
    # The projection worker appends run_settled.
    await room.settle(settled)
    emitted = list(room.emitted)
    public = await room.public_types()
    turn = await room.snapshot_turn(settled)

    blocking.release.set()
    assert await asyncio.wait_for(task, 5) is None

    # The late outcome reaches neither the Run's record nor its Room.
    assert store.runs[run_id] == settled
    assert room.emitted == emitted
    assert await room.public_types() == public
    assert await room.snapshot_turn(settled) == turn
    assert turn["state"] == "canceled"


# -- Live Steps ------------------------------------------------------------------


class FirstCallBlocks(BlockingAgent):
    """The first call waits for the cancellation signal; later ones answer."""

    async def execute(self, invocation, acceptance, *, signal):
        if self.started.is_set():
            return await AgentRuntime.execute(
                self, invocation, acceptance, signal=signal
            )
        return await super().execute(invocation, acceptance, signal=signal)


async def _live_step(catalog, agent: BlockingAgent):
    """A host whose Step ``run-fixed`` waits for its Agent."""
    run_store = InMemoryOrchestratorRunStore()
    epoch_store = InMemoryRoomEpochStore()
    await epoch_store.activate("room-1", "create-1", activated_at=NOW)
    host = _step_host(
        run_store=run_store,
        epoch_store=epoch_store,
        runtime=agent,
        run_factory=DefaultRunFactory(),
    )
    session = await host.create_session(
        conversation_id="room-1",
        profile=passthrough_profile(),
        candidate_scope=make_passthrough_run().candidate_scope,
        requesting_subject_id="user-1",
        frozen_catalog=catalog,
        session_key="run-fixed",
        run_factory=_PreparedRunFactory("run-fixed", DefaultRunFactory()),
    )
    task = asyncio.create_task(
        host.prompt("run-fixed", user_message(), client_request_id="request-1")
    )
    await asyncio.wait_for(agent.started.wait(), 5)
    return host, run_store, epoch_store, session, task


async def test_cancel_reaches_a_live_step_through_its_run_keyed_session(catalog):
    host, run_store, _epochs, _session, task = await _live_step(
        catalog, BlockingAgent()
    )
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            run_store=run_store,
            session_host=host,
            cancellation_coordinator=SimpleNamespace(
                cancel_run=AsyncMock(return_value={"call:run-fixed": "canceled"})
            ),
        )
    )

    ack = await router.route_cancellation_by_user_message(
        "user-1", reason="user:user-1"
    )
    # The signal reached the live pass, so the prompt returns.
    await asyncio.wait_for(task, 5)

    assert ack == CancellationAck(
        status="canceled", cancellation_applied=True, reconciled=True
    )
    assert run_store.runs["run-fixed"].status == "canceled"
    _assert_forgotten(host)


async def test_shutdown_during_a_live_step_forgets_its_session(catalog):
    host, run_store, _epochs, _session, task = await _live_step(
        catalog, BlockingAgent()
    )

    await asyncio.wait_for(host.shutdown(), 5)
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

    assert run_store.runs["run-fixed"].status == "failed"
    _assert_forgotten(host)


async def test_a_step_leaves_the_rooms_other_live_step_alone(catalog, monkeypatch):
    agent = FirstCallBlocks()
    agent.answers[AGENT] = [answer("second done")]
    host, run_store, epoch_store, first, first_pass = await _live_step(catalog, agent)

    prepare = AsyncMock(return_value=SimpleNamespace(snapshot=catalog))
    router = DualRuntimeRouter(
        runtime=SimpleNamespace(
            session_host=host,
            epoch_store=epoch_store,
            catalog_assembler=SimpleNamespace(prepare=prepare),
        )
    )
    envelope = SimpleNamespace(
        requesting_subject_id="user-1",
        candidate_agent_ids=["agent-1"],
        scope_source="mention",
        group_id=None,
        message_text="hi",
        attachments=[],
        addressed_agents=[],
        model_text=None,
        attachment_texts=[],
    )
    monkeypatch.setattr(
        router,
        "_resolve_envelope_and_profile",
        AsyncMock(return_value=(envelope, passthrough_profile())),
    )
    _no_room_context(monkeypatch, router)

    response = await asyncio.wait_for(
        router.process_room_user_message(
            _request(), message_id="msg-2", before_run_start=lambda: True
        ),
        5,
    )

    second_id = prepare.await_args.kwargs["run_id"]
    assert response.success is True
    second = run_store.runs[second_id]
    assert (second.status, _final_text(second)) == ("completed", "second done")
    assert host.get_session(second_id) is None
    assert host.get_session("run-fixed") is first
    assert await first.has_active_run()
    assert not first_pass.done()

    await host.shutdown()
    await asyncio.wait_for(asyncio.gather(first_pass, return_exceptions=True), 5)
