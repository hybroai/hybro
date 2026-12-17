"""End, at startup, the open Runs that nothing drives any more.

There are two kinds: a chat Run of the old model loop, and a Run whose call an
older build held for the owner's answer to a check rule.

Room chat runs on the bundled orchestrator; no new Run of a model-loop
profile (``fast``, ``ultimate``) starts. A database from before the switch
can still hold such a Run. At every start, before recovery runs, this step
asks each one to cancel through Stop's durable CAS
(``request_run_cancellation``), with no network call: cancellation recovery
then cancels its Agent calls, closes its questions and reconciles it, as
after a Stop.

A ``canceling`` Run is left to the cancellation recovery already due, and a
``finalizing`` Run, which is not cancelable, to ordinary recovery. A Run
whose cancel fails is logged and skipped; the step goes on with the others.
A failure of the read itself fails the startup.

A held Run (``end_held_runs``) is ended the same way. The owner's answer goes to
the Session's Step now, so nothing resumes such a Run; its question closes with
it. A call the owner had already approved is not held and goes on.
"""

from __future__ import annotations

from dataclasses import dataclass

from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from execution.orchestrator.persistence import CANCELABLE_RUN_STATUSES
from execution.orchestrator.ports import OrchestratorRunStore
from execution.orchestrator_routing import request_run_cancellation

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class UpgradeCounts:
    requested: int = 0
    already_canceling: int = 0
    left_finalizing: int = 0
    skipped: int = 0


async def end_model_loop_runs(run_store: OrchestratorRunStore) -> UpgradeCounts:
    """Request the cancellation of every open model-loop Run."""
    requested = already_canceling = left_finalizing = skipped = 0
    for listed in await run_store.list_open_model_loop_runs():
        if listed.status == "canceling":
            already_canceling += 1
            continue
        if listed.status not in CANCELABLE_RUN_STATUSES:
            left_finalizing += 1
            continue
        try:
            run = await run_store.load(listed.run_id)
            if run is None:
                raise LookupError("listed Run is missing")
            current = await request_run_cancellation(
                run_store, run, cause="user_requested"
            )
        except Exception as exc:
            # One Run's failure must not keep the others open.
            logger.emit(
                E.MODEL_LOOP_RUN_UPGRADE_SKIPPED,
                run_id=log_id(listed.run_id),
                error_class=type(exc).__name__,
            )
            skipped += 1
            continue
        if current.status == "canceling":
            requested += 1
        elif current.status == "finalizing":
            left_finalizing += 1
        # A Run that ended between the read and the cancel needs nothing.
    counts = UpgradeCounts(
        requested=requested,
        already_canceling=already_canceling,
        left_finalizing=left_finalizing,
        skipped=skipped,
    )
    logger.emit(
        E.MODEL_LOOP_RUNS_ENDED_AT_UPGRADE,
        requested=counts.requested,
        already_canceling=counts.already_canceling,
        left_finalizing=counts.left_finalizing,
        skipped=counts.skipped,
    )
    return counts


async def end_held_runs(run_store: OrchestratorRunStore) -> int:
    """Request the cancellation of every Run held for the owner; how many."""
    requested = skipped = 0
    for run_id in await run_store.list_held_run_ids():
        try:
            run = await run_store.load(run_id)
            if run is None:
                raise LookupError("listed Run is missing")
            await request_run_cancellation(run_store, run, cause="user_requested")
        except Exception as exc:
            # One Run's failure must not keep the others open.
            logger.emit(
                E.HELD_RUN_UPGRADE_SKIPPED,
                run_id=log_id(run_id),
                error_class=type(exc).__name__,
            )
            skipped += 1
            continue
        requested += 1
    logger.emit(E.HELD_RUNS_ENDED_AT_UPGRADE, requested=requested, skipped=skipped)
    return requested


__all__ = ["UpgradeCounts", "end_held_runs", "end_model_loop_runs"]
