"""Run-addressed generic observation delivery without process-local session state."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from common.observability import events as E
from common.observability import get_logger
from common.observability.tracing import traced_create_task

from ..budget import resumed_deadline_at
from ..kernel import KernelLifecycle, KernelRunResult, OrchestratorKernel, SystemClock
from ..lifecycle import LifecycleEmitter, SessionEvent, SessionEventListener
from ..models import OrchestratorRunState, ToolObservation, ToolSuspension
from ..persistence import SUSPENDED_RUN_STATUSES, TERMINAL_RUN_STATUSES
from ..ports import CancellationSignal, OrchestratorRunStore
from ..run_state import KernelRunBusy
from ..session import SessionConflict, schedule_run_recovery
from .errors import RecoverableAdapterError

logger = get_logger(__name__)


# A pass that has parked its Run lets it go a few writes later. A delivery
# waits that long at most, then leaves its row for the next cycle.
_DRIVER_WAIT_SECONDS = 0.05
_DRIVER_WAITS = 40
# How often it moves the watchdog when other passes keep writing theirs.
_REARMS = 4


class SessionShuttingDown(SessionConflict):
    """The runtime began shutting down; the client retries shortly."""


# Called with a Run's id after a pass over it ends and its driver let it go,
# and after a direct terminalization ends a Run outside a pass
# (``RoomSessionHost.reconcile_cancellation``, the HITL terminal failure path;
# inside recovery ``reconcile_cancellation`` runs within recovery's claim,
# which recovery releases and reports after).
RunPassEnded = Callable[[str], Awaitable[object]]


class RunPassEndHooks:
    """Runs ``hook`` in the background each time a pass over a Run ends.

    The runtime's hook projects a Run the pass ended (``nudge_after_pass``),
    so its ``run_settled`` does not wait for the periodic projection pass,
    then applies owner answers that came in while the pass ran, so the
    caller of the pass does not wait for the next one. A failure is logged;
    the periodic projection pass and the HITL reconciler catch up anyway. A
    pass that was cancelled reports nothing, and after ``close`` no hook
    starts.
    """

    def __init__(self, hook: RunPassEnded | None = None) -> None:
        self._hook = hook
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopped = False

    def notify(self, run_id: str | None, *, conversation_id: str) -> None:
        hook = self._hook
        if hook is None or run_id is None or self._stopped:
            return

        async def run_hook() -> None:
            try:
                await hook(run_id)
            except Exception as exc:
                logger.emit(
                    E.RUN_PASS_END_HOOK_FAILED,
                    exc=exc,
                    run_id=run_id,
                    conversation_id=conversation_id,
                )

        task = traced_create_task(run_hook(), name=f"run-pass-ended:{run_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @contextmanager
    def after_pass(
        self, run_id: Callable[[], str | None], *, conversation_id: str
    ) -> Iterator[None]:
        """Notify when the pass inside ends, unless it was cancelled."""
        try:
            yield
        except asyncio.CancelledError:
            raise
        except BaseException:
            self.notify(run_id(), conversation_id=conversation_id)
            raise
        self.notify(run_id(), conversation_id=conversation_id)

    def close(self) -> None:
        """Start no more hooks (shutdown, before it settles in-flight Runs).

        A hook already running is not waited for. A pass it started runs in
        the run-addressed sink and holds no lease, so after a restart
        recovery resumes its Run.
        """
        self._stopped = True


async def await_recoverable(
    work: Awaitable[KernelRunResult],
    *,
    schedule_recovery: Callable[[datetime], Awaitable[None]],
    now: Callable[[], datetime],
    conversation_id: str,
    run_id: Callable[[], str | None],
) -> KernelRunResult:
    """Request the same early wake at every accepted Kernel re-entry boundary."""
    try:
        return await work
    except RecoverableAdapterError:
        try:
            await schedule_recovery(now() + timedelta(seconds=5))
        except Exception as exc:
            # Read the Run id late: a prompt creates its Run inside ``work``.
            logger.emit(
                E.RUN_RECOVERY_SCHEDULE_FAILED,
                exc=exc,
                run_id=run_id(),
                conversation_id=conversation_id,
            )
        raise


KernelFactory = Callable[
    [OrchestratorRunState], OrchestratorKernel | Awaitable[OrchestratorKernel]
]
SignalFactory = Callable[[], CancellationSignal]
LifecycleFactory = Callable[[OrchestratorRunState], KernelLifecycle | None]


def _held_question(
    run: OrchestratorRunState, observation: ToolObservation
) -> str | None:
    """The question the observed call holds."""
    for batch in run.tool_batches:
        for entry in batch.entries:
            if (
                entry.invocation is not None
                and entry.invocation.invocation_id == observation.invocation_id
            ):
                return entry.interaction_id
    return None


def _meets_another_question(
    run: OrchestratorRunState, observation: ToolObservation
) -> bool:
    """Whether the call now holds a question the observed row does not carry.

    A progress row carries none, and would clear the question.
    """
    if not isinstance(observation.outcome, ToolSuspension):
        return False
    held = _held_question(run, observation)
    return held is not None and held != observation.outcome.interaction_id


class RunAddressedToolObservationSink:
    def __init__(
        self,
        *,
        run_store: OrchestratorRunStore,
        kernel_factory: KernelFactory,
        signal_factory: SignalFactory,
        lifecycle_factory: LifecycleFactory | None = None,
        listener: SessionEventListener | None = None,
        clock: SystemClock | None = None,
        pass_end_hooks: RunPassEndHooks | None = None,
        closed: Callable[[], bool] | None = None,
    ) -> None:
        # True once shutdown began: no pass starts after it.
        self.closed = closed or (lambda: False)
        self.run_store = run_store
        self.kernel_factory = kernel_factory
        self.signal_factory = signal_factory
        self.lifecycle_factory = lifecycle_factory
        self.listener = listener
        self.clock = clock or SystemClock()
        self.pass_end_hooks = pass_end_hooks or RunPassEndHooks()

    async def _enter(
        self, run_id: str, observation: ToolObservation
    ) -> OrchestratorRunState:
        """Load the Run for a pass, once no other pass holds its lease.

        A pass that parked the Run lets it go a few writes later, so a
        suspended Run is worth a short wait. An expired lease still blocks:
        generic recovery is due for it at once and clears it. A pass under it
        would be settled as interrupted.

        A pass writes a schedule of its own when it releases the lease, also
        when it came and went between two reads here. So only the stored
        schedule says that the watchdog is armed.

        The inbox checked the order of the call's rows before this pass. After
        a wait, or once the call's question changed between two reads here, a
        question or progress row that meets another question goes back to be
        checked again.
        """
        first: OrchestratorRunState | None = None
        waits = rearms = 0
        while True:
            if self.closed():
                raise SessionShuttingDown("the runtime is shutting down")
            run = await self.run_store.load(run_id)
            if run is None:
                raise KeyError(run_id)
            if run.status in {"canceling", *TERMINAL_RUN_STATUSES}:
                return run
            claim = run.recovery_claim
            if claim.owner_id is None:
                first = first or run
                if _meets_another_question(run, observation) and (
                    waits
                    or _held_question(run, observation)
                    != _held_question(first, observation)
                ):
                    break
                if run.status not in SUSPENDED_RUN_STATUSES or (
                    rearms and self._armed(run)
                ):
                    return run
                if rearms == _REARMS:
                    break
                rearms += 1
                await self._rearm(run)
                continue
            if (
                run.status not in SUSPENDED_RUN_STATUSES
                or claim.lease_expires_at is None
                or claim.lease_expires_at <= self.clock.now()
                or waits == _DRIVER_WAITS
            ):
                break
            waits += 1
            await asyncio.sleep(_DRIVER_WAIT_SECONDS)
        raise KernelRunBusy("another pass holds the Run")

    def _armed(self, run: OrchestratorRunState) -> bool:
        """Whether recovery wakes by the deadline the resume extends to.

        Recovery never claims a quarantined Run, so nothing can arm it.
        """
        claim = run.recovery_claim
        return (
            claim.quarantined_at is not None
            or claim.next_attempt_at is None
            or claim.next_attempt_at
            <= resumed_deadline_at(run.budget, now=self.clock.now())
        )

    async def _rearm(self, run: OrchestratorRunState) -> None:
        """Move the dormant watchdog to the deadline the resume extends to.

        No driver owns this re-entry; a crash after it is still recovered.
        """
        try:
            await schedule_run_recovery(
                self.run_store,
                run.run_id,
                next_attempt_at=resumed_deadline_at(run.budget, now=self.clock.now()),
                only_suspended=True,
            )
        except SessionConflict as exc:
            raise KernelRunBusy("the Run keeps moving") from exc

    async def deliver(self, run_id: str, observation: ToolObservation) -> None:
        run = await self._enter(run_id, observation)
        if self.closed():
            raise SessionShuttingDown("the runtime is shutting down")
        built = self.kernel_factory(run)
        kernel = await built if hasattr(built, "__await__") else built
        lifecycle = self.lifecycle_factory(run) if self.lifecycle_factory else None

        if lifecycle is None and self.listener is not None:
            emitter = LifecycleEmitter()
            emitter.subscribe(self.listener)
            sequence = 0

            async def emit_kernel_event(
                event_type: str,
                current_run: OrchestratorRunState,
                payload: dict[str, object],
            ) -> None:
                nonlocal sequence
                sequence += 1
                await emitter.emit(
                    SessionEvent(
                        event_type=event_type,  # type: ignore[arg-type]
                        session_id=current_run.session_id,
                        run_id=current_run.run_id,
                        causation_id=current_run.request.user_message_id,
                        sequence=sequence,
                        timestamp=datetime.now(UTC),
                        payload=payload or {"status": current_run.status},
                        conversation_id=current_run.conversation_id,
                        user_message_id=current_run.request.user_message_id,
                        client_request_id=current_run.client_request_id,
                    )
                )

            lifecycle = emit_kernel_event

        if self.closed():
            # Shutdown began while the Run and its kernel were read.
            raise SessionShuttingDown("the runtime is shutting down")
        with self.pass_end_hooks.after_pass(
            lambda: run_id, conversation_id=run.conversation_id
        ):
            await await_recoverable(
                kernel.observe_tool(
                    run_id,
                    observation,
                    signal=self.signal_factory(),
                    lifecycle=lifecycle,
                ),
                schedule_recovery=lambda due: schedule_run_recovery(
                    self.run_store, run_id, next_attempt_at=due
                ),
                now=self.clock.now,
                conversation_id=run.conversation_id,
                run_id=lambda: run_id,
            )
