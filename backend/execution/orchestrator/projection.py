"""Projection outbox driver and worker for terminal Run side effects.

The kernel's terminal CAS mints ``ProjectionIntent`` entries into the Run's
``projection_outbox``. Projection is never performed in-process by the kernel:
the production ``SettlingProjectionDriver`` only attempts the idempotent
settlement transition, and a leader-elected ``ProjectionOutboxWorker`` claims,
projects, completes, and (when required) blocks each intent.

The worker is store-agnostic. Concrete projectors (event append, final-message
delivery, public run status) are injected by the composition root.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta

from common.observability import events as E
from common.utils.logger import get_logger

from .models import OrchestratorRunState, ProjectionIntent
from .persistence import TERMINAL_RUN_STATUSES
from .ports import OrchestratorRunStore, RunStoreResult, StoreOutcome
from .settlement import transition_projection_settlement

logger = get_logger(__name__)

ProjectionProjector = Callable[
    [ProjectionIntent, OrchestratorRunState], Awaitable[StoreOutcome]
]
ProjectionListener = Callable[[OrchestratorRunState, ProjectionIntent], Awaitable[None]]
# Called with a Run's id after a pass over it ends (``RunPassEnded`` in
# ``a2a_runtime.observations``, spelled out: that module imports this one's
# package through the kernel).
PassEnded = Callable[[str], Awaitable[object]]

# One drain lists at most this many batches, so it stays bounded while it
# holds the worker's lock. Intents past it wait for the next drain.
MAX_LISTINGS_PER_DRAIN = 3
# Tries of one claimed intent's transition (complete, release, block) or of
# the settlement, while another writer bumps the Run's version in between.
TRANSITION_TRIES = 3

_TERMINAL_SSE_STATUS = {
    "completed": "completed",
    "failed": "failed",
    "canceled": "canceled",
    "budget_exhausted": "failed",
}


def public_terminal_status(status: str) -> str | None:
    """Map an orchestrator terminal status onto the public SSE status set."""
    return _TERMINAL_SSE_STATUS.get(status)


class SettlingProjectionDriver:
    """Production kernel projection driver (non-blocking settlement only).

    Terminal CAS already persisted the required ``ProjectionIntent`` entries
    into the Run's outbox. This driver never claims or completes intents
    in-process; the ``ProjectionOutboxWorker`` owns those transitions. ``settle``
    is safe to call immediately after terminal CAS (it replays harmlessly while
    intents remain pending) and after a worker crash (it is idempotent).
    """

    def __init__(self, run_store: OrchestratorRunStore) -> None:
        self.run_store = run_store

    async def settle(self, run_id: str) -> OrchestratorRunState:
        run = await self.run_store.load(run_id)
        if run is None:
            raise KeyError(run_id)
        now = datetime.now(UTC)
        transition = transition_projection_settlement(
            run, expected_state_version=run.state_version, updated_at=now
        )
        if transition.outcome != "accepted":
            return run
        result = await self.run_store.cas_mutate(
            transition.run,
            expected_state_version=run.state_version,
            command_id=f"settle:{run.run_id}:{run.state_version}",
        )
        return result.run if result.run is not None else run


class ProjectionOutboxWorker:
    """Leader-elected worker that drains the durable projection outbox.

    Every drain of one worker runs one at a time (``run_once``), so two
    drains never claim the same intent. Claims are not exclusive across
    processes: one backend process is the supported setup.
    """

    def __init__(
        self,
        *,
        run_store: OrchestratorRunStore,
        projectors: Mapping[str, ProjectionProjector],
        worker_id: str = "orchestrator-projection",
        lease_seconds: float = 60.0,
        max_attempts: int = 8,
        backoff_base_seconds: float = 2.0,
        backoff_max_seconds: float = 300.0,
        batch_limit: int = 100,
        after_project: ProjectionListener | None = None,
    ) -> None:
        self.run_store = run_store
        self.projectors = dict(projectors)
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        # No lease renewal during projection: the fixed lease is sized for
        # fast idempotent projectors. A claim left behind (its complete lost
        # three times, or its drain cancelled) is not harmless: the intent,
        # and the Run's run_settled after it, wait for the lease to expire
        # and a later drain. Renewal is added only if a projector becomes
        # long-running.
        self.max_attempts = max_attempts
        self.backoff_base_seconds = backoff_base_seconds
        self.backoff_max_seconds = backoff_max_seconds
        self.batch_limit = batch_limit
        self.after_project = after_project
        self._lock = asyncio.Lock()
        # Calls counted so far, and the last count a finished drain covers.
        self._requested = 0
        self._covered = 0
        self._holder: asyncio.Task[object] | None = None

    async def run_once(self, due_at: datetime | None = None) -> int:
        """Drain due intents, one drain at a time; return its progress count.

        A call returns once a drain that started after the call has
        finished. Calls that arrive while a drain runs share the next one,
        so N concurrent calls cost at most two drains. A call another drain
        covered returns 0. A projector that calls this from its own drain
        gets ``RuntimeError``: it would wait for itself.
        """
        if self._holder is not None and self._holder is asyncio.current_task():
            raise RuntimeError("projection drain re-entered")
        self._requested += 1
        mine = self._requested
        async with self._lock:
            if self._covered >= mine:
                return 0
            target = self._requested
            self._holder = asyncio.current_task()
            try:
                progressed = await self._drain(due_at)
            finally:
                self._holder = None
            # A cancelled or failed drain covers nothing; the next waiter
            # drains.
            self._covered = target
            return progressed

    async def nudge(self) -> None:
        """Drain now, after work that ended a Run; log a failure, never raise.

        ``asyncio.CancelledError`` propagates.
        """
        try:
            await self.run_once()
        except Exception as exc:
            logger.emit(E.ORCHESTRATOR_PROJECTION_NUDGE_FAILED, exc=exc)

    async def _drain(self, due_at: datetime | None) -> int:
        # One ``now`` per drain: an intent whose complete failed stays claimed
        # with a lease past it, so a later listing does not return it again.
        now = due_at or datetime.now(UTC)
        progressed = 0
        for _ in range(MAX_LISTINGS_PER_DRAIN):
            listed = await self.run_store.list_due_projection_intents(
                due_at=now, limit=self.batch_limit
            )
            # A Run's intents tie in the listing's sort; its dependent
            # settlement intent goes after its siblings in this pass.
            due = sorted(
                listed,
                key=lambda item: item[1].kind == "project_terminal_run_status",
            )
            listing_progressed = 0
            for run_id, intent in due:
                if await self._process_intent(run_id, intent.intent_id, now=now):
                    listing_progressed += 1
            progressed += listing_progressed
            if len(listed) < self.batch_limit or listing_progressed == 0:
                break
        return progressed

    async def _process_intent(  # noqa: C901
        self, run_id: str, intent_id: str, *, now: datetime
    ) -> bool:
        run = await self.run_store.load(run_id)
        if run is None:
            return False
        intent = _find_intent(run, intent_id)
        if intent is None or intent.status in {"completed", "blocked"}:
            return False

        if intent.status == "claimed":
            lease_expired = (
                intent.claim_expires_at is not None and intent.claim_expires_at <= now
            )
            if not lease_expired:
                return False
            released = await self.run_store.release_projection_intent(
                run_id,
                intent_id,
                expected_state_version=run.state_version,
                owner_id=intent.claim_owner or self.worker_id,
                next_attempt_at=now,
                now=now,
            )
            if released.run is None:
                return False
            run = released.run
            intent = _find_intent(run, intent_id)
            if intent is None or intent.status != "pending":
                return False

        if intent.status != "pending":
            return False
        if intent.kind == "project_terminal_run_status" and any(
            item.required
            and item.intent_id != intent.intent_id
            and item.status != "completed"
            for item in run.projection_outbox
        ):
            # Settlement publication is the durable dependent intent. Keep it
            # pending until final-message/event projections are acknowledged.
            return False

        claimed = await self.run_store.claim_projection_intent(
            run_id,
            intent_id,
            expected_state_version=run.state_version,
            owner_id=self.worker_id,
            lease_expires_at=now + timedelta(seconds=self.lease_seconds),
        )
        if claimed.run is None or claimed.outcome not in {"accepted", "replayed"}:
            return False
        run = claimed.run
        intent = _find_intent(run, intent_id)
        if intent is None or intent.status != "claimed":
            return False

        projector = self.projectors.get(intent.kind)
        try:
            outcome: StoreOutcome = (
                "error" if projector is None else await projector(intent, run)
            )
        except Exception as exc:
            logger.emit(
                E.ORCHESTRATOR_PROJECTION_FAILED,
                exc=exc,
                run_id=run_id,
                conversation_id=run.conversation_id,
                client_request_id=run.client_request_id,
                intent_id=intent_id,
                intent_kind=intent.kind,
            )
            outcome = "error"

        if outcome in {"accepted", "replayed"}:
            run = await self._transition_claimed(
                run,
                intent_id,
                lambda version: self.run_store.complete_projection_intent(
                    run_id,
                    intent_id,
                    expected_state_version=version,
                    owner_id=self.worker_id,
                ),
            )
            run = await self._settle(run, now)
            # The after_project listener handles non-settlement intents.
            # Canonical run_settled is projected inside its dependent
            # durable intent, before completion, by the composition root.
            if (
                intent.kind != "project_terminal_run_status"
                and run.projection_state == "settled"
                and self.after_project is not None
            ):
                await self.after_project(run, intent)
            return True

        if intent.attempt_count >= self.max_attempts:
            run = await self._transition_claimed(
                run,
                intent_id,
                lambda version: self.run_store.block_projection_intent(
                    run_id,
                    intent_id,
                    expected_state_version=version,
                    owner_id=self.worker_id,
                    reason="projection attempts exceeded",
                ),
            )
            await self._settle(run, now)
            return False

        delay = min(
            self.backoff_base_seconds * (2 ** max(intent.attempt_count - 1, 0)),
            self.backoff_max_seconds,
        )
        await self._transition_claimed(
            run,
            intent_id,
            lambda version: self.run_store.release_projection_intent(
                run_id,
                intent_id,
                expected_state_version=version,
                owner_id=self.worker_id,
                next_attempt_at=now + timedelta(seconds=delay),
                now=now,
            ),
        )
        return False

    async def _transition_claimed(
        self,
        run: OrchestratorRunState,
        intent_id: str,
        call: Callable[[int], Awaitable[RunStoreResult]],
    ) -> OrchestratorRunState:
        """Apply ``call`` to this worker's claimed intent at the Run's version.

        Another writer (``release_recovery`` after a pass, say) may bump the
        Run's version between the claim and this transition. The call is
        retried at the new version while the intent is still claimed by this
        worker, at most ``TRANSITION_TRIES`` times; any other conflict ends
        it, and the Run as last read is returned.
        """
        for _ in range(TRANSITION_TRIES):
            result = await call(run.state_version)
            if result.outcome in {"accepted", "replayed"} and result.run is not None:
                return result.run
            latest = result.run or await self.run_store.load(run.run_id)
            item = _find_intent(latest, intent_id)
            if (
                latest is None
                or item is None
                or item.status != "claimed"
                or item.claim_owner != self.worker_id
                or latest.state_version == run.state_version
            ):
                return latest or run
            run = latest
        return run

    async def _settle(
        self, run: OrchestratorRunState, now: datetime
    ) -> OrchestratorRunState:
        # Retried, as a claimed transition is, when another writer bumps the
        # Run's version first: nothing settles the Run later.
        for _ in range(TRANSITION_TRIES):
            transition = transition_projection_settlement(
                run, expected_state_version=run.state_version, updated_at=now
            )
            if transition.outcome != "accepted":
                return run
            result = await self.run_store.cas_mutate(
                transition.run,
                expected_state_version=run.state_version,
                command_id=f"settle:{run.run_id}:{run.state_version}",
            )
            if result.outcome in {"accepted", "replayed"} and result.run is not None:
                return result.run
            latest = result.run or await self.run_store.load(run.run_id)
            if latest is None or latest.state_version == run.state_version:
                return latest or run
            run = latest
        return run


def nudge_after_pass(
    *,
    run_store: OrchestratorRunStore,
    worker: ProjectionOutboxWorker,
    then: PassEnded | None,
) -> PassEnded:
    """Pass-end hook: project a Run the pass ended, then call ``then``.

    The nudge comes first, so ``run_settled`` does not wait for ``then``.
    A failed load or nudge still calls ``then`` and is raised after it, for
    the hooks to log (as the cause of ``then``'s own failure, if it fails
    too); a cancelled hook task calls nothing more.
    """

    async def after_pass(run_id: str) -> None:
        failure: Exception | None = None
        try:
            run = await run_store.load(run_id)
            if (
                run is not None
                and run.status in TERMINAL_RUN_STATUSES
                and run.projection_state == "pending"
            ):
                await worker.nudge()
        except Exception as exc:
            failure = exc
        if then is not None:
            try:
                await then(run_id)
            except Exception as exc:
                if failure is not None:
                    # Both failed: the hooks log ``then``'s, with the load's
                    # or the nudge's as its cause.
                    raise exc from failure
                raise
        if failure is not None:
            raise failure

    return after_pass


def _find_intent(
    run: OrchestratorRunState | None, intent_id: str
) -> ProjectionIntent | None:
    if run is None:
        return None
    return next(
        (item for item in run.projection_outbox if item.intent_id == intent_id), None
    )


__all__ = [
    "MAX_LISTINGS_PER_DRAIN",
    "PassEnded",
    "ProjectionListener",
    "ProjectionOutboxWorker",
    "ProjectionProjector",
    "SettlingProjectionDriver",
    "nudge_after_pass",
    "public_terminal_status",
]
