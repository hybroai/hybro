"""Process-local ``RoomAgentSession`` host.

A model-loop Run's session is keyed by its Room, so a Room has one at a time.
A ``passthrough`` Run's session is keyed by its Run id: the router creates it,
and the host drops it when the last pass on it ends, so several ``passthrough``
Runs of one Room never share a key.

The host resolves the active Room epoch from the bound epoch store and builds a
``RoomAgentSession`` with a frozen profile/catalog/scope snapshot before Run
creation. Lifecycle ``SessionEvent`` values are forwarded to an injected
listener.

The host is deliberately unreachable from routes: it exposes only the builder
surface used by the composition root and tests.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from common.observability import events as E
from common.observability import get_logger
from execution.orchestrator.a2a_runtime.catalog import FrozenToolCatalog
from execution.orchestrator.a2a_runtime.observations import (
    RunAddressedToolObservationSink,
    RunPassEndHooks,
    await_recoverable,
)
from execution.orchestrator.a2a_runtime.ports import RoomEpochStore
from execution.orchestrator.kernel import (
    KernelRunResult,
    OrchestratorKernel,
    SystemClock,
    UUIDFactory,
)
from execution.orchestrator.lifecycle import (
    LifecycleEmitter,
    SessionEvent,
    SessionEventListener,
)
from execution.orchestrator.models import (
    CandidateScopeSnapshot,
    FrozenToolCatalogSnapshot,
    ModelMessage,
    OrchestratorProfile,
    RunResourceManifestSnapshot,
    ToolObservation,
    UserMessage,
)
from execution.orchestrator.ports import OrchestratorRunStore
from execution.orchestrator.session import (
    DefaultRunFactory,
    EventCancellationSignal,
    RoomAgentSession,
    RoomAgentSessionConfig,
    RunFactory,
    SessionConflict,
)

# The lifecycle emitter waits this long for one settlement write.
LIFECYCLE_SETTLEMENT_TIMEOUT_SECONDS = 30.0
# The surface sequence awaits these emits between two consecutive checkpoints
# (tool_execution_started and model_decision).
CLIENT_QUESTION_SURFACE_EMITS = 2

KernelForCatalog = Callable[[FrozenToolCatalogSnapshot], OrchestratorKernel]


logger = get_logger(__name__)


class RoomSessionHost:
    """Registry of the active ``RoomAgentSession`` values by session key."""

    def __init__(
        self,
        *,
        kernel_factory: KernelForCatalog,
        run_store: OrchestratorRunStore,
        epoch_store: RoomEpochStore,
        listener: SessionEventListener | None = None,
        run_factory: RunFactory | None = None,
        clock: SystemClock | None = None,
        id_factory: UUIDFactory | None = None,
        pass_end_hooks: RunPassEndHooks | None = None,
    ) -> None:
        self._pass_end_hooks = pass_end_hooks or RunPassEndHooks()
        self._kernel_factory = kernel_factory
        self._run_store = run_store
        self._epoch_store = epoch_store
        self._listener = listener
        self._clock = clock or SystemClock()
        self._id_factory = id_factory or UUIDFactory()
        self._run_factory = run_factory or DefaultRunFactory(
            clock=self._clock, id_factory=self._id_factory
        )
        self._sessions: dict[str, RoomAgentSession] = {}
        # Run-keyed sessions, dropped when the last pass on them ends, and the
        # number of passes running on each key.
        self._one_pass_keys: set[str] = set()
        self._passes: dict[str, int] = {}
        # Set by shutdown: no session and no run-addressed pass starts after.
        self._closed = False

    async def create_session(
        self,
        *,
        conversation_id: str,
        profile: OrchestratorProfile,
        candidate_scope: CandidateScopeSnapshot,
        requesting_subject_id: str,
        frozen_catalog: FrozenToolCatalogSnapshot,
        resource_manifest: RunResourceManifestSnapshot | None = None,
        conversation_history: tuple[ModelMessage, ...] = (),
        client_question_kinds: tuple[str, ...] = (),
        skill_id: str | None = None,
        run_factory: RunFactory | None = None,
        session_key: str | None = None,
    ) -> RoomAgentSession:
        """Create and register a session under ``session_key``.

        The key defaults to the Room; a ``passthrough`` Run passes its Run id,
        and its session is dropped when the last pass on it ends.
        """
        one_pass = session_key is not None
        key = session_key if one_pass else conversation_id
        if self._closed:
            raise SessionConflict("the runtime is shutting down")
        if key in self._sessions:
            raise SessionConflict("a session is already active for this Room")
        epoch = await self._epoch_store.read_active(conversation_id)
        if epoch is None:
            raise SessionConflict("Room epoch is not active")
        config = RoomAgentSessionConfig(
            session_id=f"room:{conversation_id}:epoch:{epoch.epoch}",
            conversation_id=conversation_id,
            profile=profile,
            candidate_scope=candidate_scope,
            room_epoch=epoch.epoch,
            requesting_subject_id=requesting_subject_id,
            tool_catalog=FrozenToolCatalog(frozen_catalog),
            frozen_tool_catalog=frozen_catalog,
            resource_manifest=resource_manifest,
            conversation_history=conversation_history,
            client_question_kinds=client_question_kinds,
            skill_id=skill_id,
        )
        lifecycle = self._new_lifecycle_emitter()
        session = RoomAgentSession(
            config=config,
            kernel=self._kernel_factory(frozen_catalog),
            run_store=self._run_store,
            run_factory=run_factory or self._run_factory,
            lifecycle=lifecycle,
            clock=self._clock,
        )
        self._sessions[key] = session
        if one_pass:
            self._one_pass_keys.add(key)
        return session

    def get_session(self, session_key: str) -> RoomAgentSession | None:
        return self._sessions.get(session_key)

    def drop_session(self, session_key: str) -> None:
        self._sessions.pop(session_key, None)
        self._one_pass_keys.discard(session_key)

    async def prompt(
        self,
        session_key: str,
        message: UserMessage,
        *,
        client_request_id: str | None = None,
    ) -> KernelRunResult:
        session = self._require_session(session_key)
        return await self._pass(
            session_key,
            session,
            session.prompt(message, client_request_id=client_request_id),
        )

    async def continue_run(self, session_key: str) -> KernelRunResult:
        session = self._require_session(session_key)
        return await self._pass(session_key, session, session.continue_run())

    async def observe_tool(
        self, session_key: str, observation: ToolObservation
    ) -> KernelRunResult:
        session = self._require_session(session_key)
        return await self._pass(session_key, session, session.observe_tool(observation))

    async def _pass(
        self,
        session_key: str,
        session: RoomAgentSession,
        work: Awaitable[KernelRunResult],
    ) -> KernelRunResult:
        """Run one pass; a Run-keyed session goes when its last pass ends.

        An answer can start a pass while the one before still emits its end,
        so the session stays registered until no pass runs on it.
        """
        self._passes[session_key] = self._passes.get(session_key, 0) + 1
        try:
            return await self._await_recoverable(session, work)
        finally:
            left = self._passes[session_key] - 1
            if left:
                self._passes[session_key] = left
            else:
                del self._passes[session_key]
                if (
                    session_key in self._one_pass_keys
                    and self._sessions.get(session_key) is session
                ):
                    self.drop_session(session_key)

    async def _await_recoverable(
        self, session: RoomAgentSession, work: Awaitable[KernelRunResult]
    ) -> KernelRunResult:
        # The session releases its execution lease before the pass ends here.
        with self._pass_end_hooks.after_pass(
            lambda: session.run_id, conversation_id=session.config.conversation_id
        ):
            return await await_recoverable(
                work,
                schedule_recovery=lambda due: session.schedule_recovery(
                    next_attempt_at=due
                ),
                now=self._clock.now,
                conversation_id=session.config.conversation_id,
                run_id=lambda: session.run_id,
            )

    async def abort(self, conversation_id: str) -> None:
        await self._require_session(conversation_id).abort()

    async def signal_run_cancellation(self, run, cancellation_command_id: str) -> None:
        """Signal a matching hosted Run without waiting for it to stop.

        A ``passthrough`` Run's session is keyed by the Run; any other by its
        Room.
        """

        session = self._sessions.get(run.run_id) or self._sessions.get(
            run.conversation_id
        )
        if session is None or not session.owns_run(run.run_id):
            return
        await session.signal_interrupt(run.run_id, cancellation_command_id)

    async def interrupt_run(self, run, cancellation_command_id: str) -> bool:
        """Signal a matching hosted Run and wait briefly for it to stop."""

        session = self._sessions.get(run.run_id) or self._sessions.get(
            run.conversation_id
        )
        if session is None or not session.owns_run(run.run_id):
            return True
        return await session.interrupt(run.run_id, cancellation_command_id)

    async def reconcile_cancellation(self, run) -> KernelRunResult:
        """Close a durably canceling Run through the existing terminalizer.

        Its end is reported to the pass-end hooks, as a pass's is, so the
        Run is projected at once. Inside recovery this runs within its
        claim, and recovery reports the Run again after it releases it.
        """

        if run.status != "canceling" or run.cancellation_command_id is None:
            raise SessionConflict("Run is not pending durable cancellation")
        if run.tool_catalog is None:
            raise SessionConflict("Run has no frozen tool catalog")
        emitter = self._new_lifecycle_emitter()

        async def emit(event_type, current, payload):
            await emitter.emit(
                SessionEvent(
                    event_type=event_type,
                    session_id=f"cancel:{current.run_id}",
                    run_id=current.run_id,
                    causation_id=current.request.user_message_id,
                    sequence=current.state_version,
                    timestamp=self._clock.now(),
                    payload=payload,
                    conversation_id=current.conversation_id,
                    user_message_id=current.request.user_message_id,
                    client_request_id=current.client_request_id,
                )
            )

        with self._pass_end_hooks.after_pass(
            lambda: run.run_id, conversation_id=run.conversation_id
        ):
            return await self._kernel_factory(run.tool_catalog).terminalize(
                run.run_id,
                status="canceled",
                reason="cancellation requested",
                cancellation_cause=run.cancellation_cause,
                lifecycle=emit,
            )

    def observation_sink(self) -> RunAddressedToolObservationSink:
        """Re-entry surface for observations with or without a live session."""

        def kernel_for_run(run) -> OrchestratorKernel:
            if run.tool_catalog is None:
                raise SessionConflict("Run has no frozen tool catalog")
            return self._kernel_factory(run.tool_catalog)

        def lifecycle_for_run(initial_run):
            emitter = self._new_lifecycle_emitter()

            async def emit(event_type, run, payload):
                # Re-entry forwards every lifecycle boundary and awaits the
                # durable listener before the Kernel checkpoints a public Tool
                # terminal as emitted.
                # The observation checkpoint version is durable and monotonic.
                # call_id is also included in downstream delivery identity, so
                # parallel results at the same version cannot collide.
                await emitter.emit(
                    SessionEvent(
                        event_type=event_type,
                        session_id=f"run-addressed:{initial_run.run_id}",
                        run_id=run.run_id,
                        causation_id=run.request.user_message_id,
                        sequence=run.state_version,
                        timestamp=self._clock.now(),
                        payload=payload,
                        conversation_id=run.conversation_id,
                        user_message_id=run.request.user_message_id,
                        client_request_id=run.client_request_id,
                    )
                )

            return emit

        return RunAddressedToolObservationSink(
            run_store=self._run_store,
            kernel_factory=kernel_for_run,
            signal_factory=EventCancellationSignal,
            lifecycle_factory=lifecycle_for_run,
            clock=self._clock,
            pass_end_hooks=self._pass_end_hooks,
            closed=lambda: self._closed,
        )

    def _new_lifecycle_emitter(self) -> LifecycleEmitter:
        # Agent-card terminal projection performs durable Run/binding reads,
        # Mongo replacement, and room-event append. Allow it to finish under
        # transient local/replica-set latency.
        emitter = LifecycleEmitter(
            settlement_timeout_seconds=LIFECYCLE_SETTLEMENT_TIMEOUT_SECONDS,
            error_hook=lambda exc: logger.emit(
                E.ORCHESTRATOR_LIFECYCLE_LISTENER_FAILED, exc=exc
            ),
        )
        if self._listener is not None:
            emitter.subscribe(self._listener)
        return emitter

    async def shutdown(self) -> None:
        """Shut down every in-process session and forget it.

        Each session settles its in-flight Run as ``failed`` with reason
        ``interrupted``; see ``RoomAgentSession.shutdown``.
        ``RoomAgentSession.abort`` is the user-facing cancellation path and
        persists ``canceled``; do not call it here.
        """
        self._closed = True
        for session in list(self._sessions.values()):
            await session.shutdown()
        self._sessions.clear()
        # A pass still running finds its session gone and drops nothing.
        self._one_pass_keys.clear()

    def _require_session(self, session_key: str) -> RoomAgentSession:
        if self._closed:
            raise SessionConflict("the runtime is shutting down")
        session = self._sessions.get(session_key)
        if session is None:
            raise SessionConflict("no active session for this Room")
        return session


__all__ = [
    "KernelForCatalog",
    "RoomSessionHost",
]
