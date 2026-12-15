"""An owner's answer that finds the Run busy is applied by the reconciler.

A Step's one call is held by a check rule. The owner can answer as soon as the
Question is stored, before the pass that asked has suspended the Run. The answer
is then recorded, reads as accepted and is parked; it is applied once the pass
has ended, by the pass-end hook or by the HITL reconciler.

Everything from the answer to the kernel is the production code: the HITL
service, its coordinator and reconciler, both approval repositories (over an
in-memory Mongo collection), the container's question and resume ports, the
run-addressed observation sink and the kernel. Only Mongo, the room message
store and event delivery are replaced.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

import container
import orchestrator_composition
from approval.adapters import HITLDeliveryAdapter
from approval.application import HITLApplicationCoordinator
from approval.factory import create_hitl_service
from approval.reconciler import HITLLifecycleReconciler
from approval.repository import HITLLifecycleStore, HITLRequestStore
from common.dto import RunEventNotification
from execution.adapters.session_host import RoomSessionHost
from execution.orchestrator.a2a_runtime.observations import (
    RunAddressedToolObservationSink,
    RunPassEndHooks,
)
from execution.orchestrator.models import TERMINAL_RUN_STATUSES
from execution.orchestrator.session import RoomAgentSession
from tests._in_memory_mongo import collection
from tests._orchestrator_helpers import (
    NOW,
    NeverCancelled,
    drain_pass_end_hooks,
    session_config,
)
from tests._rule_ask_helpers import AskingAgentRuntime, RoomLog
from tests.test_orchestrator_passthrough import AGENT, answer, make_passthrough_kernel


class _Recorder:
    """Any awaited call is recorded and succeeds."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        async def record(*_args, **_kwargs):
            self.calls.append(name)
            return True

        return record


# The request store methods the container exposes as HITL persistence.
_REQUEST_STORE_METHODS = frozenset(
    {
        "cas_update_hitl_request",
        "cas_update_hitl_request_strict",
        "claim_hitl_open_projection",
        "claim_hitl_request",
        "complete_hitl_open_projection",
        "count_hitl_requests_for_message",
        "create_hitl_request",
        "create_or_reuse_pending_hitl_request",
        "fenced_update_hitl_request",
        "find_pending_hitl_request_for_agent_message",
        "get_hitl_request",
        "get_pending_hitl_requests",
        "get_pending_hitl_requests_for_message",
        "get_pending_hitl_requests_for_message_strict",
        "get_pending_hitl_requests_strict",
        "persist_hitl_interaction_metadata",
        "persist_hitl_request_id_on_message",
        "persist_hitl_user_answer",
        "persist_pending_hitl_on_agent_message",
        "release_hitl_open_projection",
        "update_agent_message_task_state",
        "update_hitl_request",
    }
)


class _Persistence:
    """The container's HITL persistence: the request store and room reads."""

    def __init__(self, requests: HITLRequestStore, run) -> None:
        self._requests = requests
        self._run = run

    def __getattr__(self, name: str):
        if name not in _REQUEST_STORE_METHODS:
            raise AttributeError(name)
        return getattr(self._requests, name)

    async def get_room_user_message_by_message_id(self, message_id):
        return SimpleNamespace(
            message_id=message_id,
            room_id=self._run.conversation_id,
            client_request_id=self._run.client_request_id,
        )

    async def resolve_client_request_id_for_message_id(self, _message_id):
        return self._run.client_request_id

    async def reset_last_notified_state(self, *_args, **_kwargs):
        return True

    async def get_room_agent_message_by_message_id(self, *_args, **_kwargs):
        return None


class _RoomFiles:
    @asynccontextmanager
    async def write_lease(self, *_args, **_kwargs):
        yield


async def _owner_and_a_step(*, pass_end=False, session_key=None):
    """A Step whose one call the rule holds; ``world.start`` runs its first pass."""
    room = RoomLog()
    runtime = AskingAgentRuntime({AGENT: "rule_ask_echo"})
    runtime.answers[AGENT] = [answer("Done.")]
    kernel, store, _, _history, _run_id = await make_passthrough_kernel(runtime=runtime)
    return await _owner_around(
        kernel, store, runtime, room, pass_end=pass_end, session_key=session_key
    )


async def _owner_and_a_held_step(**kwargs):
    world = await _owner_and_a_step(**kwargs)
    assert (await world.start()).outcome == "awaiting_user"
    return world


def _live_session_host(kernel, store, room, hooks, session_key):
    run_id = next(iter(store.runs))
    assert session_key in {run_id, store.runs[run_id].conversation_id}
    host = RoomSessionHost(
        kernel_factory=lambda _catalog: kernel,
        run_store=store,
        epoch_store=None,
        pass_end_hooks=hooks,
    )
    config = replace(session_config(), profile=store.runs[run_id].profile)
    session = RoomAgentSession(config=config, kernel=kernel, run_store=store)
    session._run_id = run_id
    session._emit_kernel_event = lambda *event: room.lifecycle(*event)
    host._sessions[session_key] = session
    if session_key == run_id:
        host._one_pass_keys.add(run_id)
    return host


async def _owner_around(kernel, store, tools, room, *, pass_end, session_key):
    """The production answer path around one Run and its kernel.

    ``pass_end`` applies parked answers when a pass ends, as the container
    wires it. ``session_key`` registers a live session under that key: the Run
    id, as a Step's, which goes with its last pass, or the Room id, which
    stays. With None, every pass and answer is run-addressed.
    """
    run_id = next(iter(store.runs))
    reconcilers: list[HITLLifecycleReconciler] = []

    async def apply_parked(ended_run_id):
        await reconcilers[0].apply_parked_run_answers(ended_run_id)

    hooks = RunPassEndHooks(apply_parked if pass_end else None)
    # With no live session on the Run, answers go through the sink.
    session_host = SimpleNamespace(get_session=lambda _session_key: None)
    if session_key is not None:
        session_host = _live_session_host(kernel, store, room, hooks, session_key)
    runtime = SimpleNamespace(
        run_store=store,
        session_host=session_host,
        observation_sink=RunAddressedToolObservationSink(
            run_store=store,
            kernel_factory=lambda _run: kernel,
            signal_factory=NeverCancelled,
            lifecycle_factory=lambda _run: room.lifecycle,
            pass_end_hooks=hooks,
        ),
        pass_end_hooks=hooks,
    )

    requests_collection = collection("hitl_requests")
    lifecycle = HITLLifecycleStore(
        interactions=collection("hitl_interactions"),
        resume_commands=collection("hitl_resume_commands"),
        hitl_requests=requests_collection,
    )
    requests = HITLRequestStore(
        hitl_requests=requests_collection, message_writer=_Recorder()
    )
    # The production unique indexes, enforced by the in-memory collection.
    await lifecycle.ensure_indexes()
    await requests.ensure_indexes()
    application = HITLApplicationCoordinator(lifecycle=lifecycle)

    async def project_run_answer(hitl_result, response):
        # The container's projector only checks the route; the store moves
        # run_projection_status to applied.
        del hitl_result, response

    application.bind_run_answer_projector(project_run_answer)

    async def run_state(requested_run_id):
        run = await store.load(requested_run_id)
        return run.status if run is not None else "missing"

    controls: list[tuple[str, str, str]] = []

    async def publish_control(kind, interaction, request_ids):
        """The container's canonical HITL control events, into the Room."""
        run = await store.load(interaction["orchestration_run_id"])
        if kind == "run_resumed" and run.status in {
            "canceling",
            *TERMINAL_RUN_STATUSES,
        }:
            return
        interaction_id = interaction["interaction_id"]
        payload = (
            {
                "interaction_id": interaction_id,
                "request_ids": request_ids,
                "requested_at": NOW,
            }
            if kind == "run_waiting_input"
            else {
                "interaction_id": interaction_id,
                "resolved_request_ids": request_ids,
                "resumed_at": NOW,
            }
        )
        status, _ = await room.publisher.emit_checked_identified(
            RunEventNotification(
                conversation_id=run.conversation_id,
                event_id=f"public:{run.run_id}:{kind}:{interaction_id}",
                run_id=run.run_id,
                seq=run.state_version,
                run_event_type=kind,
                payload=payload,
                correlation_id=run.client_request_id,
            )
        )
        controls.append((kind, interaction_id, status.value))

    service = create_hitl_service(
        persistence=_Persistence(requests, store.runs[run_id]),
        delivery=HITLDeliveryAdapter(room.publisher),
        lifecycle=lifecycle,
        application=application,
        room_files=_RoomFiles(),
        canonical_control_publisher=publish_control,
        canonical_run_state_reader=run_state,
        supervisor_resume=container.supervisor_resume_port(lambda: runtime),
        public_text_sanitizer=lambda text, *_args, **_kwargs: text,
    )
    reconciler = HITLLifecycleReconciler(
        lifecycle=lifecycle, service=service, application=application
    )
    reconcilers.append(reconciler)
    if pass_end:
        application.bind_parked_run_check(container.parked_run_check(lambda: runtime))

    kernel.rule_question = container.rule_question_port(service)
    kernel.run_question_closeout = orchestrator_composition.run_question_closeout(
        service.cancel_requests_for_message
    )
    kernel.canonical_event_reader = room.read
    mode = store.runs[run_id].profile.profile_id
    await room.lifecycle("run_started", store.runs[run_id], {"mode": mode})

    async def start():
        if session_key is not None:
            return await session_host.continue_run(session_key)
        with hooks.after_pass(lambda: run_id, conversation_id="room-1"):
            return await kernel.run(
                run_id, signal=NeverCancelled(), lifecycle=room.lifecycle
            )

    return SimpleNamespace(
        hooks=hooks,
        session_host=session_host,
        kernel=kernel,
        service=service,
        application=application,
        reconciler=reconciler,
        lifecycle=lifecycle,
        store=store,
        tools=tools,
        room=room,
        run_id=run_id,
        controls=controls,
        start=start,
    )


async def _question_for(world, call_id):
    rows = await world.service.persistence.get_pending_hitl_requests_strict(
        world.store.runs[world.run_id].conversation_id
    )
    (row,) = [row for row in rows if row["source_step_id"] == call_id]
    return SimpleNamespace(
        **{k: row[k] for k in ("room_id", "interaction_id", "request_id")}
    )


async def _the_question(world):
    """The Step's one open Question."""
    (entry,) = (await world.store.load(world.run_id)).tool_batches[0].entries
    return await _question_for(world, entry.call_id)


async def _answer(world, question, text):
    return await world.application.handle_batch_response(
        world.service,
        conversation_id=question.room_id,
        interaction_id=question.interaction_id,
        answers=[{"request_id": question.request_id, "user_input": text}],
        user_id="owner-1",
    )


async def _turn(world):
    run = await world.store.load(world.run_id)
    return await world.room.snapshot_turn(run)


async def _fail_the_run(world):
    await world.kernel.terminalize(
        world.run_id,
        status="failed",
        reason="interrupted",
        lifecycle=world.room.lifecycle,
    )


async def _answered_before_the_step_suspends(world, *, park_after_the_pass=False):
    """Approve while the pass starts the held row; return the Question and the
    answer's status, once the pass and its hooks ended.

    With ``park_after_the_pass`` the answer reads the Run as busy, but is
    parked only after the pass ended and its hook found nothing.
    """
    seen: list[object] = []
    lifecycle = world.room.lifecycle
    reading_busy = asyncio.Event()
    parked = asyncio.Event()
    mark = world.lifecycle.mark_interaction_application_state

    async def park_late(interaction_id, **kwargs):
        if kwargs.get("error") == "run_busy" and not parked.is_set():
            reading_busy.set()
            await parked.wait()
        return await mark(interaction_id, **kwargs)

    if park_after_the_pass:
        world.lifecycle.mark_interaction_application_state = park_late

    async def answer_at_the_held_start(event_type, run, payload):
        if event_type == "tool_execution_started" and not seen:
            stored = await world.store.load(world.run_id)
            (entry,) = stored.tool_batches[0].entries
            assert (stored.status, entry.rule_hold.state) == ("running", "asked")
            question = await _question_for(world, entry.call_id)
            seen.append(question)
            if park_after_the_pass:
                seen.append(asyncio.create_task(_answer(world, question, "Approve")))
                await reading_busy.wait()
            else:
                seen.append(await _answer(world, question, "Approve"))
        await lifecycle(event_type, run, payload)

    world.room.lifecycle = answer_at_the_held_start

    held = await world.start()

    assert held.outcome == "awaiting_user"
    assert world.tools.execute_log == []
    question, answered = seen
    if park_after_the_pass:
        await drain_pass_end_hooks(world.hooks)
        assert (await world.store.load(world.run_id)).status == "awaiting_user"
        parked.set()
        answered = await answered
    await drain_pass_end_hooks(world.hooks)
    return question, answered["status"]


async def _step_applied(world, question):
    """The Step ran its approved call once and completed."""
    done = await world.store.load(world.run_id)
    assert done.status == "completed"
    (entry,) = done.tool_batches[0].entries
    assert entry.rule_hold.state == "approved"
    assert world.tools.execute_log == [entry.call_id]
    finished = await world.lifecycle.get_interaction_strict(question.interaction_id)
    assert finished["status"] == "applied"
    return done


async def test_a_steps_question_and_answer_reach_the_room_with_its_request_id():
    world = await _owner_and_a_held_step()
    question = await _the_question(world)
    turn = await _turn(world)
    assert turn["state"] == "awaiting_input"
    assert turn["active_interaction_id"] == question.interaction_id

    assert (await _answer(world, question, "Approve"))["status"] == "applied"

    done = await _step_applied(world, question)
    assert [(kind, interaction) for kind, interaction, _ in world.controls] == [
        ("run_waiting_input", question.interaction_id),
        ("run_resumed", question.interaction_id),
    ]
    records = await world.room.store.read_range(
        "room-1", after=-1, limit=10_000, include_skipped=False
    )
    hitl = [
        record["payload_public"]
        for record in records
        if record["kind"] in {"hitl_request", "hitl_response"}
        or record["payload_public"].get("type") in {"run_waiting_input", "run_resumed"}
    ]
    assert len(hitl) == 4
    assert {
        item.get("client_request_id") or item.get("correlation_id") for item in hitl
    } == {done.client_request_id}
    await world.room.settle(done)
    assert (await world.room.snapshot_turn(done))["state"] == "completed"


async def test_an_answer_before_the_step_suspends_is_applied_by_the_reconciler():
    world = await _owner_and_a_step()

    question, status = await _answered_before_the_step_suspends(world)

    assert status == "accepted"
    waiting = await world.store.load(world.run_id)
    assert waiting.status == "awaiting_user"
    (entry,) = waiting.tool_batches[0].entries
    assert entry.rule_hold.state == "asked"
    parked = await world.lifecycle.get_interaction_strict(question.interaction_id)
    assert parked["status"] == "applying"
    assert parked["application_error"] == "run_busy"
    # The answer is shown as received, so no Question is open in the Room.
    assert (await _turn(world))["state"] == "active"

    counts = await world.reconciler.reconcile_lifecycle()

    assert counts["applications"] == 1
    assert counts["errors"] == 0
    done = await _step_applied(world, question)
    # The reconciler resumes again under the same event id; the Room keeps one.
    assert [kind for kind, _, _ in world.controls] == [
        "run_waiting_input",
        "run_resumed",
        "run_resumed",
    ]
    assert (await world.room.public_types()).count("run_resumed") == 1
    await world.room.settle(done)
    assert (await world.room.snapshot_turn(done))["state"] == "completed"

    again = await world.reconciler.reconcile_lifecycle()

    assert again["errors"] == 0
    assert world.tools.execute_log == [entry.call_id]


@pytest.mark.parametrize("late_park", [False, True], ids=["parked", "parked-late"])
@pytest.mark.parametrize("session_key", [None, "run-1", "room-1"])
async def test_an_answer_before_the_step_suspends_is_applied_when_its_pass_ends(
    session_key, late_park
):
    # A Step's own session ends with its pass, so the hook's delivery is
    # run-addressed; a session that stays has released its lease by then.
    world = await _owner_and_a_step(pass_end=True, session_key=session_key)

    question, status = await _answered_before_the_step_suspends(
        world, park_after_the_pass=late_park
    )

    assert status == "accepted"
    await _step_applied(world, question)
    kept = world.session_host.get_session(session_key) is not None
    assert kept is (session_key == "room-1")
    counts = await world.reconciler.reconcile_lifecycle()
    assert counts["applications"] == 0


async def test_shutdown_interrupts_a_steps_pass_that_a_hook_drives():
    world = await _owner_and_a_step(pass_end=True, session_key="room-1")
    running = asyncio.Event()
    interrupted: list[str] = []

    async def execute(invocation, _acceptance, *, signal):
        del signal
        running.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.append(invocation.invocation_id)
            raise

    world.tools.execute = execute
    answering = asyncio.create_task(_answered_before_the_step_suspends(world))
    await asyncio.wait_for(running.wait(), 5)

    world.hooks.close()
    await world.session_host.shutdown()
    await asyncio.wait_for(answering, 5)

    ended = await world.store.load(world.run_id)
    (entry,) = ended.tool_batches[0].entries
    assert interrupted == [entry.call_id]
    assert ended.status == "failed"
    assert ended.terminal_reason == "interrupted"


async def test_a_steps_open_question_is_closed_when_the_step_fails():
    world = await _owner_and_a_held_step()
    question = await _the_question(world)

    await _fail_the_run(world)

    pending = await world.service.persistence.get_pending_hitl_requests_strict("room-1")
    assert pending == []
    closed = await world.lifecycle.get_interaction_strict(question.interaction_id)
    assert closed["status"] == "canceled"
    # A late click finds nothing to answer.
    assert (await world.reconciler.reconcile_lifecycle())["errors"] == 0


async def test_a_steps_parked_answer_is_closed_when_the_step_fails():
    world = await _owner_and_a_step()
    question, status = await _answered_before_the_step_suspends(world)
    assert status == "accepted"

    await _fail_the_run(world)
    counts = await world.reconciler.reconcile_lifecycle()

    assert counts["errors"] == 0
    closed = await world.lifecycle.get_interaction_strict(question.interaction_id)
    assert closed["status"] == "failed"
    # Its answer was already shown as received; nothing is left to reconcile.
    assert closed["terminal_reconciled"] is True
    again = await world.reconciler.reconcile_lifecycle()
    assert again["terminal_interactions"] == 0
    assert world.tools.execute_log == []
