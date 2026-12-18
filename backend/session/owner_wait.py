"""The wait of a Step for the owner's answer to a check rule.

A send asks the owner's check rules before any Run exists. "Allow" starts the
Run at once. Any other answer is a ``StepHold`` on the Step: a denied Step ends
with no Run, and an "ask" Step waits until the owner answers the question
``approval`` keeps. ``OwnerWait`` is the only code that asks the rules, changes
a hold, creates or withdraws the question, and starts the Run.

Every step of it can be lost: a crash, a store or a log that fails. So a hold
carries ``pending_at`` while work is due. ``finish_due``, which a leader-only
sweep calls, does that work again, and every part of it may be repeated.

Two callers can cross: one read the Step before the other moved its hold. Each
change names the state it read, so one of them wins. The loser of a start or of
a creation reads the Step again afterwards and undoes its own work. When it
died before that, nothing would, so a canceled hold keeps its marker for
``CROSSING_SECONDS`` while a question or a Run may still appear.

A client's cancel of an approved Step is stored on the hold
(``cancel_requested_at``) before the engine is asked. Only the last read before
a start looks at it: it schedules nothing, and ends the hold for the client
instead, since no Run exists then and none can come. A cancel the engine lost
or never got, a crash included, therefore never lets the sweep start the call.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from common.dto import AgentInfo, CancellationAck, ExecutionAck, ExecutionRequest
from common.dto.hitl import (
    HITLApplicationRoute,
    HITLEvidenceOrigin,
    HITLPublicSource,
    HITLRouteSnapshot,
)
from common.errors import NotFoundError
from common.observability import events as E
from common.observability import log_id
from common.protocols import ExecutionEngine
from common.utils.context_utils import split_agent_mentions
from common.utils.logger import get_logger
from common.utils.time import utcnow
from session.models import (
    HoldStart,
    HoldState,
    SessionRecord,
    SessionStepRecord,
    StepHold,
)
from session.projection import RUN_NOT_STARTED
from session.protocols import CallRules, OwnerQuestions, SessionStore
from session.rule_question import (
    APPROVE,
    REJECT,
    Sanitize,
    call_label,
    rule_question_text,
    step_question_id,
)
from session.waiter import CorrelatedOutcome, SessionWaiter

logger = get_logger(__name__)

# The reason of a Step whose question the owner left unanswered.
QUESTION_EXPIRED = "The owner did not answer in time."
# Work due this long is the sweep's; whoever marked it has finished by then.
FINISH_AFTER_SECONDS = 30
# Holds the sweep reads per cycle.
FINISH_PAGE = 50
# How long a canceled hold is looked at again for a question or a Run that a
# crossing creation or start may still bring.
CROSSING_SECONDS = 30
# A question that could not be created for this long fails its Step.
CREATE_QUESTION_SECONDS = 600
# The question's statuses, as ``approval`` stores them: one the owner can
# still answer, and one whose creation has not finished.
_OPEN_QUESTION = frozenset({"open", "partially_answered"})
_CREATING_QUESTION = "materializing"
# A hold has at most three states one after the other, so a caller that loses
# a move reads the Step again at most this often.
_MOVES = 3


class OwnerWait:
    def __init__(
        self,
        *,
        store: SessionStore,
        engine: ExecutionEngine,
        rules: CallRules,
        questions: OwnerQuestions,
        waiter: SessionWaiter,
        sanitize: Sanitize,
        secrets: Callable[[], tuple[str, ...]],
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._store = store
        self._engine = engine
        self._rules = rules
        self._questions = questions
        self._waiter = waiter
        self._sanitize = sanitize
        self._secrets = secrets
        self._now = now
        self._starts_enabled = False
        # The messages whose approved start this process works on now.
        self._starting: set[str] = set()

    def enable_starts(self) -> None:
        """Let approvals start Runs; called once the engine can run one. An
        approval before that is stored, and the sweep starts it."""
        self._starts_enabled = True

    # -- A send --------------------------------------------------------------

    async def ask(
        self,
        record: SessionRecord,
        *,
        step_id: str,
        agent: AgentInfo,
        text: str,
        files: bool,
        start: HoldStart,
    ) -> StepHold | None:
        """Ask the owner's rules about a new call; None when they allow it.

        Rules that cannot be read fail the Step: no call goes out unchecked.
        """
        now = self._now()

        def hold(state: HoldState, **values: Any) -> StepHold:
            return StepHold(
                state=state,
                start=start,
                open=state == "waiting",
                pending_at=now,
                changed_at=now,
                **values,
            )

        try:
            checked = await self._rules.check_agent_call(agent.agent_id)
            if checked.answer == "allow":
                return None
            if checked.answer != "ask":
                return hold("denied", rule_id=checked.rule_id)
            label = call_label(
                agent.raw_card,
                agent_id=agent.agent_id,
                registry_name=agent.name,
                skill_id=start.skill_id,
            )
            arguments: dict[str, Any] = {"task": split_agent_mentions(text)[0]}
            if files:
                arguments["attachment_refs"] = True
            question = rule_question_text(
                label, arguments, sanitize=self._sanitize, secrets=self._secrets()
            )
        except Exception as exc:
            logger.emit(
                E.SESSION_RULE_CHECK_FAILED,
                exc=exc,
                session_id=log_id(record.session_id),
                client_request_id=log_id(step_id),
                agent_id=log_id(agent.agent_id),
            )
            return hold("failed", reason=RUN_NOT_STARTED)
        return hold(
            "waiting", rule_id=checked.rule_id, question=question, agent_label=label
        )

    def start_allowed(self, request: ExecutionRequest, ack: ExecutionAck) -> None:
        """Start the Run of a call the rules allow."""
        self._engine.schedule_orchestration(request, ack)

    async def begin(
        self, record: SessionRecord, step: SessionStepRecord, hold: StepHold | None
    ) -> tuple[SessionRecord | None, SessionStepRecord | None]:
        """Act on the hold of a Step whose send starts no Run.

        Adds ``hold`` when a faster repeat stored the Step without one. Then
        creates the question of a waiting Step and finishes the end of any
        other. A failure of either is logged and left to the sweep. Returns
        the Session and the Step as last read: the caller refuses the send
        when the Session closed or is gone.
        """
        assert record.conversation_id is not None
        # No Run starts for this message now, so its claim goes back.
        self._engine.release_unstarted(
            record.conversation_id, step.user_message_id, step.step_id
        )
        if step.hold is None:
            assert hold is not None
            await self._store.add_hold(step, hold)
        current, latest = await self._read(step)
        if current is None or latest is None:
            await self._settle(step, self._drop(step))
            return current, latest
        hold = latest.hold
        if hold is None:
            # Its client canceled it before the hold was there.
            await self._settle(latest, self._end_unheld(current, step))
            return current, latest
        if hold.ended:
            await self._settle(latest, self._finish_end(current, latest))
        elif hold.state == "waiting" and _stopping(current):
            await self._settle(latest, self._end(current, latest, "canceled"))
        elif hold.state == "waiting":
            try:
                await self._create_question(current, latest)
            except Exception as exc:
                self._log_ask_failed(latest, exc)
            else:
                await self._settle(latest, self._check_question(latest))
        return await self._read(step)

    # -- The owner's answer (approval's ``StepQuestions``) --------------------

    async def accepts_answer(self, session_id: str, step_id: str) -> bool:
        """Whether the owner's answer still counts, or already did."""
        step = await self._store.step(session_id, step_id)
        hold = step.hold if step is not None else None
        return hold is not None and (hold.state == "waiting" or hold.answer is not None)

    async def answered(
        self, session_id: str, step_id: str, answer: Literal["approve", "reject"]
    ) -> bool:
        """Store the owner's answer, then start or end the Step.

        True once this answer is stored, also on a repeat and when the Step
        has ended since: an error after that is logged and is the sweep's.
        False when the Step ended without an answer.
        """
        step = await self._store.step(session_id, step_id)
        if step is None or step.hold is None:
            return False
        if step.hold.answer is not None or step.hold.state != "waiting":
            return step.hold.answer == answer
        moved = await self._move(
            step, "approved" if answer == "approve" else "refused", answer=answer
        )
        if moved is None:
            latest = await self._store.step(session_id, step_id)
            return (
                latest is not None
                and latest.hold is not None
                and latest.hold.answer == answer
            )
        await self._settle(moved, self._finish(moved))
        return True

    async def question_ended(self, session_id: str, step_id: str, outcome: str) -> None:
        """The question ended without an answer: the Step ends, if it waits."""
        step = await self._store.step(session_id, step_id)
        if step is None or step.hold is None or step.hold.state != "waiting":
            return
        if outcome == "canceled":
            moved = await self._move(step, "refused")
        else:
            moved = await self._move(
                step,
                "failed",
                reason=QUESTION_EXPIRED if outcome == "expired" else RUN_NOT_STARTED,
            )
        if moved is not None:
            await self._settle(moved, self._finish(moved))

    # -- The client's cancel, the close and the delete ------------------------

    async def cancel_waiting(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> SessionStepRecord:
        """Cancel a Step for its client while it waits for the owner.

        Returns the Step as it now stands. An answer or an end that came first
        stays: an ended hold keeps its state, and an approved Step is canceled
        through its Run.
        """
        if step.hold is None or step.hold.state != "waiting":
            return step
        moved = await self._move(step, "canceled", client_canceled_at=self._now())
        if moved is None:
            return await self._store.step(step.session_id, step.step_id) or step
        await self._settle(moved, self._finish_end(record, moved))
        return moved

    async def cancel_requested(self, step: SessionStepRecord) -> SessionStepRecord:
        """Store that the client asked to cancel an approved Step, before the
        engine is asked; the first time stays. Returns the Step as it now
        stands. From then on no new start is scheduled for it."""
        latest = await self._store.request_hold_cancel(
            step.session_id, step.step_id, self._now()
        )
        return latest or step

    async def stop(self, record: SessionRecord) -> bool:
        """End every unfinished wait of a closing Session.

        Returns whether all are finished; one that is not keeps the close
        pending.
        """
        finished = True
        for step in await self._store.held_steps(record.session_id):
            if not await self._settle(step, self._stop_step(record, step)):
                finished = False
        return finished

    async def _stop_step(self, record: SessionRecord, step: SessionStepRecord) -> bool:
        for _ in range(_MOVES):
            assert step.hold is not None
            if step.hold.ended:
                return await self._finish_end(record, step)
            if step.hold.state == "approved":
                outcome = await self._outcome(record, step)
                has_run = await self._has_run(record, step)
                if has_run or outcome.seen or outcome.not_started:
                    return await self._confirm_start(
                        record, step, outcome, has_run=has_run
                    )
            moved = await self._move(step, "canceled")
            if moved is not None:
                return await self._finish_end(record, moved)
            latest = await self._store.step(step.session_id, step.step_id)
            if latest is None:
                return True
            step = latest
        return False

    # -- The sweep -------------------------------------------------------------

    async def finish_due(self, *, limit: int = FINISH_PAGE) -> int:
        """Do the work that is due on one bounded page of holds, oldest first.

        Returns how many are finished. One that is not moves behind the
        others, so holds that keep failing do not fill every page.
        """
        before = self._now() - timedelta(seconds=FINISH_AFTER_SECONDS)
        finished = 0
        for step in await self._store.holds_due(before=before, limit=limit):
            if await self._settle(step, self._finish(step)):
                finished += 1
                continue
            assert step.hold is not None
            try:
                await self._store.mark_hold_pending(
                    step.session_id,
                    step.step_id,
                    at=self._now(),
                    expected=step.hold.pending_at,
                )
            except Exception as exc:
                self._log_failed(step, exc)
        return finished

    async def _finish(self, step: SessionStepRecord) -> bool:
        """Do the work due on one hold; whether none is left."""
        assert step.hold is not None
        record = await self._store.get(step.session_id)
        if record is None:
            return await self._drop(step)
        if step.hold.ended:
            return await self._finish_end(record, step)
        if step.hold.state == "approved":
            return await self._start(record, step)
        return await self._finish_question(record, step)

    # -- The question ------------------------------------------------------------

    async def _finish_question(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> bool:
        """Create the question of a waiting Step, or log one nobody saw."""
        if _stopping(record):
            return await self._end(record, step, "canceled")
        if await self._question_shown(record, step):
            return await self._store.clear_hold_pending(step, open=True)
        question_id = step_question_id(step.user_message_id)
        status = await self._questions.interaction_status(question_id)
        if status in _OPEN_QUESTION:
            # Creating it again would raise its version, and an Inbox page
            # that shows it could not cancel it any more.
            await self._questions.log_open_interaction(question_id)
            if not await self._question_shown(record, step):
                return False
            return await self._store.clear_hold_pending(step, open=True)
        if status not in (None, _CREATING_QUESTION):
            # Answered or ended before the Step heard: ``approval`` tells the
            # Step, and creating it again would fail or hide that answer.
            return False
        try:
            await self._create_question(record, step)
        except Exception as exc:
            waited = (self._now() - step.sent_at).total_seconds()
            if waited < CREATE_QUESTION_SECONDS:
                raise
            self._log_ask_failed(step, exc)
            return await self._end(record, step, "failed", reason=RUN_NOT_STARTED)
        return await self._check_question(step)

    async def _create_question(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> None:
        """Create the question and log it; raises unless both are done."""
        assert step.hold is not None and step.hold.question is not None
        assert record.conversation_id is not None
        created = await self._questions.request_interaction(
            conversation_id=record.conversation_id,
            user_message_id=step.user_message_id,
            interaction_id=step_question_id(step.user_message_id),
            application_route=HITLApplicationRoute.SESSION_STEP,
            public_source=HITLPublicSource.SYSTEM,
            evidence_origin=HITLEvidenceOrigin.SYSTEM,
            route_snapshot=HITLRouteSnapshot(
                route=HITLApplicationRoute.SESSION_STEP,
                session_id=step.session_id,
                step_id=step.step_id,
            ),
            questions=[
                {
                    "prompt": step.hold.question,
                    "prompt_type": "approval",
                    "choices": [APPROVE, REJECT],
                }
            ],
        )
        if not created:
            raise RuntimeError("The owner's question was not created")

    async def _check_question(self, step: SessionStepRecord) -> bool:
        """After creating the question: take it back if the Step ended
        meanwhile; whether no work is left."""
        record, latest = await self._read(step)
        if record is None or latest is None:
            return await self._settle(step, self._drop(step))
        assert latest.hold is not None
        if latest.hold.state == "waiting":
            if _stopping(record):
                return await self._settle(latest, self._end(record, latest, "canceled"))
            if not await self._question_shown(record, latest):
                # Its event is another writer's to log, or was lost: the
                # sweep looks again.
                return False
            return await self._store.clear_hold_pending(latest, open=True)
        if latest.hold.state == "approved":
            # Answered already; that call goes on from here.
            return False
        try:
            await self._questions.withdraw_interaction(
                step_question_id(step.user_message_id)
            )
        except Exception as exc:
            self._log_ask_failed(step, exc)
            await self._mark_again(step)
            return False
        return latest.hold.pending_at is None

    async def _question_shown(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> bool:
        outcome = await self._outcome(record, step)
        return step_question_id(step.user_message_id) in outcome.questions

    # -- The start ---------------------------------------------------------------

    async def _start(self, record: SessionRecord, step: SessionStepRecord) -> bool:
        """Start an approved Step's Run, once; whether its Run is confirmed."""
        message_id = step.user_message_id
        if not self._starts_enabled or message_id in self._starting:
            # Two at once could both read that nothing started, and the second
            # would repeat a start of the first that failed meanwhile.
            return False
        self._starting.add(message_id)
        try:
            # Read before the log, for the same reason. The task lasts as long
            # as its Run, so a Run that exists is confirmed, or its cancel
            # repeated, while it is pending.
            pending = self._engine.is_orchestration_pending(message_id)
            outcome = await self._outcome(record, step)
            has_run = await self._has_run(record, step)
            if has_run or outcome.seen or outcome.not_started:
                return await self._confirm_start(record, step, outcome, has_run=has_run)
            if pending:
                return False
            return await self._schedule(record, step)
        finally:
            self._starting.discard(message_id)

    async def _schedule(self, record: SessionRecord, step: SessionStepRecord) -> bool:
        """Schedule the Run, unless an ending came first; its confirmation
        is the next pass's."""
        request, ack = _start_request(record, step)
        current, latest = await self._read(step)
        if current is None or latest is None:
            return await self._drop(step)
        if latest.hold is None or latest.hold.state != "approved":
            return False
        if _stopping(current) or latest.client_canceled_at is not None:
            return await self._end(current, latest, "canceled")
        asked = latest.hold.cancel_requested_at
        if asked is not None:
            # The client asked to cancel, and its cancel may be lost. No Run
            # exists and none can come, so the client is told "canceled". A
            # mark the client's cancel wrote after the read above is set
            # again to this earlier time; nothing compares the two.
            return await self._end(
                current, latest, "canceled", client_canceled_at=asked
            )
        # No await from here to the call: one process starts it once, and an
        # ending has little room to cross it. ``_check_start`` covers the rest.
        if self._engine.is_orchestration_pending(step.user_message_id):
            return False
        self._engine.schedule_orchestration(request, ack)
        await self._check_start(record, step)
        return False

    async def _confirm_start(
        self,
        record: SessionRecord,
        step: SessionStepRecord,
        outcome: CorrelatedOutcome,
        *,
        has_run: bool,
    ) -> bool:
        """Close an approved hold whose start happened; whether it is closed.

        A Run that exists, or a start that failed (its client read ``failed``),
        is never started again. When the client canceled the Step or the
        Session is closing, the Run is canceled first: nothing else repeats a
        cancel that a crash or a failure lost. A Run that had ended keeps its
        result. Otherwise the log must show the start, since from then on the
        log decides the state a client reads.
        """
        if (has_run or outcome.seen) and (
            _stopping(record) or step.client_canceled_at is not None
        ):
            if await self._cancel(record, step) == "pending":
                return False
        elif not outcome.seen and not outcome.not_started:
            return False
        return await self._store.clear_hold_pending(step, open=False)

    async def _check_start(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> None:
        """After scheduling: cancel the own start if an ending crossed it."""
        try:
            current, latest = await self._read(step)
            if (
                current is not None
                and not _stopping(current)
                and latest is not None
                and latest.client_canceled_at is None
                and latest.hold is not None
                and latest.hold.state == "approved"
            ):
                return
            finished = await self._cancel(record, latest or step) != "pending"
        except Exception:
            await self._mark_again(step)
            raise
        if not finished:
            await self._mark_again(step)

    # -- The end -------------------------------------------------------------------

    async def _end(
        self,
        record: SessionRecord,
        step: SessionStepRecord,
        state: HoldState,
        *,
        reason: str | None = None,
        client_canceled_at: datetime | None = None,
    ) -> bool:
        """Move a hold to its end and finish it; whether no work is left.

        False also when another caller moved it first: that caller, or the
        sweep, goes on from there. ``client_canceled_at`` labels the end as
        the client's cancel, in the same write.
        """
        moved = await self._move(
            step, state, reason=reason, client_canceled_at=client_canceled_at
        )
        return moved is not None and await self._finish_end(record, moved)

    async def _finish_end(self, record: SessionRecord, step: SessionStepRecord) -> bool:
        """Withdraw, cancel and log what an ended hold left; may be repeated.

        Returns whether the marker is cleared. It stays while a cancel is not
        finished, and for ``CROSSING_SECONDS`` while a question or a Run that
        crossed the end may still appear.
        """
        hold = step.hold
        assert hold is not None and record.conversation_id is not None
        may_appear = False
        if hold.question is not None:
            found = await self._questions.withdraw_interaction(
                step_question_id(step.user_message_id)
            )
            may_appear = not found and hold.answer is None
        has_run = False
        if hold.answer == "approve":
            canceled = await self._cancel(record, step)
            if canceled == "pending":
                return False
            may_appear = canceled == "gone"
            has_run = await self._has_run(record, step)
        if not has_run:
            # A Run logs its own end.
            await self._engine.end_unstarted(
                record.conversation_id,
                step.user_message_id,
                step.step_id,
                "failed" if hold.state == "failed" else "canceled",
            )
        if (
            hold.state == "canceled"
            and may_appear
            and self._now() - hold.changed_at < timedelta(seconds=CROSSING_SECONDS)
        ):
            return False
        return await self._store.clear_hold_pending(step, open=False)

    async def _end_unheld(self, record: SessionRecord, step: SessionStepRecord) -> bool:
        assert record.conversation_id is not None
        await self._engine.end_unstarted(
            record.conversation_id, step.user_message_id, step.step_id, "canceled"
        )
        return True

    async def _drop(self, step: SessionStepRecord) -> bool:
        """Remove a Step its send stored after the Session was deleted."""
        if step.hold is not None and step.hold.question is not None:
            await self._questions.withdraw_interaction(
                step_question_id(step.user_message_id)
            )
        await self._store.delete_step(step.session_id, step.step_id)
        return True

    async def _cancel(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> Literal["canceled", "pending", "gone"]:
        """Cancel the Run or the start of a Step.

        ``gone``: the engine knows neither. ``pending``: the Run is claimed,
        but its calls or its settlement are not finished. A failure raises.
        """
        assert record.conversation_id is not None
        try:
            ack = await self._engine.cancel(
                record.conversation_id,
                step.user_message_id,
                requested_by_user_id=record.owner_user_id,
                cause=(
                    "user_requested"
                    if step.client_canceled_at is not None
                    else "room_closed"
                ),
            )
        except (KeyError, NotFoundError):
            return "gone"
        if isinstance(ack, CancellationAck) and not ack.reconciled:
            return "pending"
        return "canceled"

    # -- Shared ----------------------------------------------------------------------

    async def _read(
        self, step: SessionStepRecord
    ) -> tuple[SessionRecord | None, SessionStepRecord | None]:
        """The Session, then the Step, as they are now."""
        record = await self._store.get(step.session_id)
        return record, await self._store.step(step.session_id, step.step_id)

    async def _move(
        self, step: SessionStepRecord, state: HoldState, **values: Any
    ) -> SessionStepRecord | None:
        assert step.hold is not None
        return await self._store.move_hold(
            step.session_id,
            step.step_id,
            step.hold.state,
            state,
            at=self._now(),
            **values,
        )

    async def _outcome(
        self, record: SessionRecord, step: SessionStepRecord
    ) -> CorrelatedOutcome:
        assert record.conversation_id is not None
        return await self._waiter.scan(
            record.conversation_id, step.step_id, after=step.event_seq
        )

    async def _has_run(self, record: SessionRecord, step: SessionStepRecord) -> bool:
        assert record.conversation_id is not None
        return await self._engine.has_run(record.conversation_id, step.user_message_id)

    async def _settle(self, step: SessionStepRecord, work: Awaitable[bool]) -> bool:
        """Await ``work``; a failure is logged, and the marker keeps it due."""
        try:
            return await work
        except Exception as exc:
            self._log_failed(step, exc)
            return False

    async def _mark_again(self, step: SessionStepRecord) -> None:
        """Mark the hold, and the close of a closed Session, due again."""
        now = self._now()
        for mark in (
            lambda: self._store.mark_hold_pending(
                step.session_id, step.step_id, at=now
            ),
            lambda: self._store.mark_close_pending(step.session_id, now),
        ):
            try:
                await mark()
            except Exception as exc:
                self._log_failed(step, exc)

    @staticmethod
    def _log_ask_failed(step: SessionStepRecord, exc: Exception) -> None:
        logger.emit(E.SESSION_RULE_ASK_FAILED, exc=exc, **_step_ids(step))

    @staticmethod
    def _log_failed(step: SessionStepRecord, exc: Exception) -> None:
        logger.emit(E.SESSION_OWNER_WAIT_FAILED, exc=exc, **_step_ids(step))


def _step_ids(step: SessionStepRecord) -> dict[str, str]:
    return {
        "session_id": log_id(step.session_id),
        "client_request_id": log_id(step.step_id),
    }


def _stopping(record: SessionRecord) -> bool:
    return record.status == "closed" or record.deleting_at is not None


def _start_request(
    record: SessionRecord, step: SessionStepRecord
) -> tuple[ExecutionRequest, ExecutionAck]:
    """The request and the ack an allowed send starts its Run with.

    The text and the files are in the stored message, which the engine reads
    by the ack's id.
    """
    assert record.conversation_id is not None and step.hold is not None
    start = step.hold.start
    return (
        ExecutionRequest(
            conversation_id=record.conversation_id,
            sender_id=record.owner_user_id,
            sender_name=record.client_label,
            client_request_id=step.step_id,
            mode="passthrough",
            agent_scope={"source": "mention", "agent_ids": [step.agent_id]},
            client_question_kinds=start.client_question_kinds,
            skill_id=start.skill_id,
            time_limit_seconds=start.time_limit_seconds,
        ),
        ExecutionAck(
            conversation_id=record.conversation_id,
            message_id=step.user_message_id,
            success=True,
            should_start_orchestration=True,
            preflight_outcome="ready",
        ),
    )


__all__ = ["QUESTION_EXPIRED", "OwnerWait"]
