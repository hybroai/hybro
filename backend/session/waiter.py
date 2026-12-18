"""What the durable event log says about a session's requests.

The durable room event log is the only source. Lifecycle events are records of
kind ``run_event`` whose ``payload_public`` carries the run's ``type``,
``run_id``, ``correlation_id`` (the request's ``client_request_id``) and
``payload``. Owner decisions arrive as ``hitl_response`` records carrying
``status`` and ``run_id``. The waiter matches on the correlation id, so a
retried request finds the earlier outcome.

Questions are ``hitl_request`` records, and how each ended is the
``hitl_response`` record of the same request. Both carry the request's
``client_request_id``, so a Question belongs to the Step that asked it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from common.utils.time import ensure_utc
from session.rule_question import APPROVE, REJECT

if TYPE_CHECKING:
    # A type only: ``session.protocols`` names this module's stream types.
    from session.protocols import ConversationEventsPort

_RUN_EVENT = "run_event"
_HITL_RESPONSE = "hitl_response"
_HITL_REQUEST = "hitl_request"
_SETTLED = "run_settled"
_WAITING_INPUT = "run_waiting_input"
_RESUMED = "run_resumed"
_STARTED = "run_started"
_TOOL_START = "tool_execution_start"
# The passthrough kernel's internal tool that forwards questions to the owner.
_SURFACE_TOOL = "surface_agent_questions"
_PROCESSING_STATUS = "processing_status"
_CLIENT_QUESTION = "client_question"
# A send's terminal processing statuses. One with no run event before it ends
# the request: a cancel before the Run, or a start that failed.
TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "canceled", "rejected", "expired", "rate_limited", "error"}
)


@dataclass(slots=True)
class AskedQuestion:
    """One Question (an interaction) as the event log recorded it.

    ``items`` and ``answers`` are keyed by the member's request id; ``status``
    is the first response's status, ``None`` while nothing ended it.
    """

    question_id: str
    source: str | None = None
    prompt_type: str | None = None
    asked_at: datetime | None = None
    # request id -> (question index, header, prompt)
    items: dict[str, tuple[int, str | None, str]] = field(default_factory=dict)
    status: str | None = None
    resolved_at: datetime | None = None
    answers: dict[str, str] = field(default_factory=dict)
    # ``owner`` or ``client`` from the first answer; None when nothing
    # answered or the event predates the field.
    answered_by: str | None = None
    answered_by_client_id: str | None = None
    answered_by_person: bool | None = None

    def note_request(self, payload: dict[str, Any], at: datetime | None) -> None:
        if self.asked_at is None:
            self.asked_at = at
        self.source = self.source or _text(payload.get("source"))
        self.prompt_type = self.prompt_type or _text(payload.get("prompt_type"))
        request_id = _text(payload.get("request_id"))
        prompt = payload.get("prompt")
        if request_id and isinstance(prompt, str):
            index = payload.get("question_index")
            self.items[request_id] = (
                index if isinstance(index, int) else len(self.items),
                _text(payload.get("header")),
                prompt,
            )

    def note_response(self, payload: dict[str, Any], at: datetime | None) -> None:
        status = _text(payload.get("status"))
        if self.status is None and status:
            self.status = status
            self.resolved_at = at
            answered_by = payload.get("answered_by")
            if status == "responded" and answered_by in {"owner", "client"}:
                self.answered_by = answered_by
                if answered_by == "client":
                    self.answered_by_client_id = _text(
                        payload.get("answered_by_client_id")
                    )
                mark = payload.get("answered_by_person")
                self.answered_by_person = mark if isinstance(mark, bool) else None
        request_id = _text(payload.get("request_id"))
        answer = _text(payload.get("answer_text"))
        if request_id and answer and status == "responded":
            self.answers[request_id] = answer


# A question's status within one round moves only up this order; statuses of
# the same rank never replace each other, so the first terminal record counts.
_TRACK_RANK = {
    "held": 0,
    "passing_on": 1,
    "passed_on": 2,
    "with_owner": 2,
    "answered": 3,
    "canceled": 3,
    "expired": 3,
    "replied": 3,
}
_RESPONSE_STATUS = {
    "responded": "answered",
    "canceled": "canceled",
    "error": "canceled",
    "expired": "expired",
}
_CLIENT_ACTION_STATUS = {
    "held": "held",
    "passed_on": "passing_on",
    "replied": "replied",
}
# A rule's ask is answered with one of these fixed choices.
_DECISIONS = {APPROVE: "approve", REJECT: "reject"}


def asks_before_run(payload: dict[str, Any]) -> bool:
    """Whether a ``hitl_request`` is a check rule's question of a Step that
    waits with no Run. A question of a Run names the Run."""
    return payload.get("source") == "system" and not payload.get("run_id")


def question_kind(prompt_type: str | None) -> str:
    """A ``hitl_request``'s kind: permission, sign_in or information."""
    if prompt_type == "approval":
        return "permission"
    if prompt_type == "authentication":
        return "sign_in"
    return "information"


@dataclass(slots=True)
class QuestionTrack:
    """One question's latest round, as the Step's log recorded it.

    ``status`` is None until a record gives it one (a question published to
    the owner reads ``with_owner`` from its ``run_waiting_input``, or from its
    own record when the Step has no Run yet). ``seq``
    and ``at`` are the log record that last changed the status.
    """

    question_id: str
    round: int = 0
    asked_by: str = "agent"
    kinds: set[str] = field(default_factory=set)
    # A client_question record exists: the question is of a kind held for
    # the Session's client.
    client_held: bool = False
    status: str | None = None
    decision: str | None = None
    answered_by: str | None = None
    seq: int | None = None
    at: datetime | None = None
    # From the latest client_question record: the Run that holds the
    # question and the interaction's revision.
    run_id: str | None = None
    revision: int | None = None

    def move(self, status: str, record: dict[str, Any]) -> bool:
        """Take ``status`` if it is ahead of the current one."""
        if self.status is not None and (
            _TRACK_RANK[status] <= _TRACK_RANK[self.status]
        ):
            return False
        self.status = status
        self.seq = int(record.get("room_seq") or 0) or None
        self.at = _event_time(record.get("ts"))
        return True

    def note_client(
        self, payload: dict[str, Any], record: dict[str, Any], round_: int
    ) -> None:
        if round_ < self.round:
            # A late record of an earlier round.
            return
        if round_ > self.round:
            self.round = round_
            self.status = None
            self.decision = None
            self.answered_by = None
            self.seq = None
            self.at = None
        self.client_held = True
        run_id = _text(payload.get("run_id"))
        self.run_id = run_id or self.run_id
        revision = payload.get("interaction_revision")
        if isinstance(revision, int) and not isinstance(revision, bool):
            self.revision = revision
        self.move(_CLIENT_ACTION_STATUS[payload["action"]], record)

    def note_request(self, payload: dict[str, Any]) -> None:
        if payload.get("source") == "system":
            self.asked_by = "system"
        self.kinds.add(question_kind(_text(payload.get("prompt_type"))))

    def note_waiting(self, record: dict[str, Any]) -> None:
        if self.status is None:
            self.move("with_owner", record)
        elif self.status == "passing_on":
            self.move("passed_on", record)

    def note_response(self, payload: dict[str, Any], record: dict[str, Any]) -> None:
        status = _RESPONSE_STATUS.get(_text(payload.get("status")) or "")
        if status is None or not self.move(status, record):
            return
        if status != "answered":
            return
        answered_by = payload.get("answered_by")
        if answered_by in {"owner", "client"}:
            self.answered_by = answered_by
        if self.asked_by == "system" and self.kinds == {"permission"}:
            self.decision = _DECISIONS.get(_text(payload.get("answer_text")) or "")


@dataclass(slots=True)
class CorrelatedOutcome:
    """What the event log says about one request's run."""

    seen: bool = False
    run_id: str | None = None
    last_type: str | None = None
    # Paused from run_waiting_input until run_resumed or settlement; the kernel
    # emits further tool events after the pause, so the last type is not enough.
    paused: bool = False
    settlement: dict[str, Any] | None = None
    rejected: bool = False
    last_seq: int = 0
    # When the request's run last changed (answers, resumes, settlement).
    last_event_at: datetime | None = None
    started_at: datetime | None = None
    user_message_id: str | None = None
    # The called agent's tool label, "Agent name - skill".
    agent_label: str | None = None
    not_started: bool = False
    # The request's Questions by interaction id, in the order they were asked.
    questions: dict[str, AskedQuestion] = field(default_factory=dict)
    # The (interaction, round) held for the client: set by a ``held`` record,
    # cleared by a ``passed_on`` or ``replied`` record of the same pair, by
    # ``run_waiting_input`` or by the settlement. A record of another pair,
    # such as a reply's record written after its re-ask was held, clears
    # nothing.
    held_question: tuple[str, int] | None = None
    # interaction id -> the action of its latest round ("held", "passed_on"
    # or "replied"), and that round
    client_questions: dict[str, str] = field(default_factory=dict)
    client_question_rounds: dict[str, int] = field(default_factory=dict)
    # interaction id -> the status of its latest round, in the order first
    # seen: every question of the request, held for the client or not.
    question_tracks: dict[str, QuestionTrack] = field(default_factory=dict)
    _canceled_hitl_runs: set[str] = field(default_factory=set)
    # interaction id -> an ending logged before its question: a cancel can
    # end a question while its request is being written.
    _early_endings: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def held(self) -> bool:
        """A question of this request is held for its client."""
        return self.held_question is not None

    @property
    def waiting_input(self) -> bool:
        return self.settlement is None and self.paused

    @property
    def question_canceled(self) -> bool:
        """Whether a question of this request's run was canceled."""
        return self.run_id is not None and self.run_id in self._canceled_hitl_runs

    def absorb(self, record: dict[str, Any], correlation_id: str) -> None:
        self.last_seq = max(self.last_seq, int(record.get("room_seq") or 0))
        payload = record.get("payload_public")
        if not isinstance(payload, dict):
            return
        kind = record.get("kind")
        if kind in (_HITL_REQUEST, _HITL_RESPONSE, _CLIENT_QUESTION):
            self._absorb_question_record(kind, payload, record, correlation_id)
            return
        if kind == _PROCESSING_STATUS:
            self._absorb_status(payload, correlation_id)
            return
        if kind != _RUN_EVENT or payload.get("correlation_id") != correlation_id:
            return
        event_type = payload.get("type")
        if not isinstance(event_type, str):
            return
        run_id = payload.get("run_id")
        at = _event_time(record.get("ts"))
        if at is not None and (self.last_event_at is None or at > self.last_event_at):
            self.last_event_at = at
        self.seen = True
        # A Run that started after all follows its own events.
        self.not_started = False
        self.run_id = run_id if isinstance(run_id, str) else self.run_id
        self.last_type = event_type
        inner = payload.get("payload")
        self._note_details(event_type, inner if isinstance(inner, dict) else {}, at)
        if event_type == _WAITING_INPUT:
            self.paused = True
            self.held_question = None
            self._note_waiting(inner, record)
        elif event_type == _RESUMED:
            self.paused = False
        if event_type == _SETTLED:
            self.paused = False
            self.held_question = None
            settlement = payload.get("payload")
            self.settlement = settlement if isinstance(settlement, dict) else {}
            # A reject is an owner HITL cancel on this run before settlement.
            self.rejected = (
                self.settlement.get("status") == "canceled"
                and self.run_id in self._canceled_hitl_runs
            )

    def _absorb_question_record(
        self,
        kind: str,
        payload: dict[str, Any],
        record: dict[str, Any],
        correlation_id: str,
    ) -> None:
        if kind == _CLIENT_QUESTION:
            self._absorb_client_question(payload, record, correlation_id)
        else:
            self._absorb_hitl(kind, payload, record, correlation_id)

    def _absorb_client_question(
        self,
        payload: dict[str, Any],
        record: dict[str, Any],
        correlation_id: str,
    ) -> None:
        if payload.get("client_request_id") != correlation_id:
            return
        at = _event_time(record.get("ts"))
        if at is not None and (self.last_event_at is None or at > self.last_event_at):
            self.last_event_at = at
        action = payload.get("action")
        interaction_id = payload.get("interaction_id")
        round_ = payload.get("round", 0)
        if (
            not isinstance(interaction_id, str)
            or action not in {"held", "passed_on", "replied"}
            or not isinstance(round_, int)
            or isinstance(round_, bool)
        ):
            return
        if round_ >= self.client_question_rounds.get(interaction_id, 0):
            # A late record of an earlier round leaves the latest one.
            self.client_questions[interaction_id] = action
            self.client_question_rounds[interaction_id] = round_
        self._track(interaction_id).note_client(payload, record, round_)
        pair = (interaction_id, round_)
        if action == "held":
            self.held_question = pair
        elif self.held_question == pair:
            self.held_question = None

    def _absorb_status(self, payload: dict[str, Any], correlation_id: str) -> None:
        if (
            payload.get("client_request_id") == correlation_id
            and payload.get("status") in TERMINAL_STATUSES
            and not self.seen
        ):
            # Ended before any Run: no start grace applies any more.
            self.not_started = True

    def _absorb_hitl(
        self,
        kind: str,
        payload: dict[str, Any],
        record: dict[str, Any],
        correlation_id: str,
    ) -> None:
        self._note_question(kind, payload, record, correlation_id)
        if kind == _HITL_RESPONSE:
            run_id = payload.get("run_id")
            if payload.get("status") == "canceled" and isinstance(run_id, str):
                self._canceled_hitl_runs.add(run_id)

    def _note_question(
        self,
        kind: str,
        payload: dict[str, Any],
        record: dict[str, Any],
        correlation_id: str,
    ) -> None:
        if payload.get("client_request_id") != correlation_id:
            return
        question_id = _text(payload.get("interaction_id")) or _text(
            payload.get("request_id")
        )
        if question_id is None:
            return
        at = _event_time(record.get("ts"))
        if kind == _HITL_REQUEST:
            question = self.questions.setdefault(
                question_id, AskedQuestion(question_id=question_id)
            )
            question.note_request(payload, at)
            track = self._track(question_id)
            track.note_request(payload)
            if asks_before_run(payload):
                # No Run says that it waits: the question is the owner's now.
                track.move("with_owner", record)
                ending = self._early_endings.pop(question_id, None)
                if ending is not None:
                    question.note_response(ending, at)
                    track.note_response(ending, record)
            return
        question = self.questions.get(question_id)
        if question is None:
            self._early_endings[question_id] = payload
        else:
            question.note_response(payload, at)
        track = self.question_tracks.get(question_id)
        if track is not None:
            track.note_response(payload, record)

    def _note_waiting(self, inner: object, record: dict[str, Any]) -> None:
        """A ``run_waiting_input`` naming one of the request's questions."""
        waiting_on = inner.get("interaction_id") if isinstance(inner, dict) else None
        track = (
            self.question_tracks.get(waiting_on)
            if isinstance(waiting_on, str)
            else None
        )
        if track is not None:
            track.note_waiting(record)

    def _track(self, question_id: str) -> QuestionTrack:
        track = self.question_tracks.get(question_id)
        if track is None:
            track = self.question_tracks[question_id] = QuestionTrack(question_id)
        return track

    def _note_details(
        self, event_type: str, inner: dict[str, Any], at: datetime | None
    ) -> None:
        """The request's message, start time, and called agent."""
        if event_type == _STARTED:
            message_id = inner.get("user_message_id")
            if isinstance(message_id, str) and message_id:
                self.user_message_id = message_id
            self.started_at = _event_time(inner.get("started_at")) or at
        elif event_type == _TOOL_START and self.agent_label is None:
            tool = inner.get("tool_name")
            if isinstance(tool, str) and tool and tool != _SURFACE_TOOL:
                self.agent_label = tool


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _event_time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return ensure_utc(value) if isinstance(value, datetime) else None


def _absorb_into(
    outcomes: dict[str, CorrelatedOutcome], record: dict[str, Any]
) -> None:
    """Absorb one record into the outcome of each correlation id it concerns;
    a run event of a correlation id not in ``outcomes`` is skipped."""
    payload = record.get("payload_public")
    if not isinstance(payload, dict):
        return
    if record.get("kind") == _HITL_RESPONSE:
        # The reject check matches owner frames on the run id.
        for correlation_id, outcome in outcomes.items():
            outcome.absorb(record, correlation_id)
        return
    if record.get("kind") in (
        _HITL_REQUEST,
        _PROCESSING_STATUS,
        _CLIENT_QUESTION,
    ):
        # A Question follows its request's run_started; a status names its
        # request too.
        correlation_id = payload.get("client_request_id")
        known = (
            outcomes.get(correlation_id) if isinstance(correlation_id, str) else None
        )
        if known is not None:
            known.absorb(record, correlation_id)
        return
    correlation_id = payload.get("correlation_id")
    if record.get("kind") == _RUN_EVENT and isinstance(correlation_id, str):
        known = outcomes.get(correlation_id)
        if known is not None:
            known.absorb(record, correlation_id)


class SessionWaiter:
    """Reads a conversation's event log; it never waits for a run."""

    def __init__(
        self,
        events: ConversationEventsPort,
        *,
        start_grace_seconds: float,
        page_size: int = 500,
    ) -> None:
        self._events = events
        # The client event stream reads the same log.
        self.events = events
        self.start_grace_seconds = start_grace_seconds
        self._page_size = page_size

    async def latest_seq(self, conversation_id: str) -> int:
        return await self._events.latest_seq(conversation_id)

    async def scan(
        self,
        conversation_id: str,
        correlation_id: str,
        *,
        after: int,
        until: int | None = None,
    ) -> CorrelatedOutcome:
        """Read every event after ``after`` once, without waiting.

        With ``until``, the read stops after that sequence: a Step read at
        the record that ended it reads only its own stretch of the log. A
        settled Run's outcome does not change after its settlement, so the
        bound gives a settled Step the outcome of an unbounded scan.
        """
        outcome = CorrelatedOutcome(last_seq=after)
        await self._read_new(conversation_id, correlation_id, outcome, until)
        return outcome

    async def outcomes(
        self, conversation_id: str, correlation_ids: list[str], *, after: int
    ) -> dict[str, CorrelatedOutcome]:
        """Several requests' outcomes from one pass of the log after ``after``.

        Each outcome is the one ``scan`` gives that request from the same
        position, since every record is absorbed per correlation id; the
        caller passes the smallest position among the requests.
        """
        outcomes = {
            correlation_id: CorrelatedOutcome(last_seq=after)
            for correlation_id in correlation_ids
        }
        if not outcomes:
            return outcomes
        cursor = after
        while True:
            page = await self._events.read_range(
                conversation_id, after=cursor, limit=self._page_size
            )
            for record in page:
                _absorb_into(outcomes, record)
            last = max((int(r.get("room_seq") or 0) for r in page), default=cursor)
            if len(page) < self._page_size or last <= cursor:
                return outcomes
            cursor = last

    async def asked(self, conversation_id: str, interaction_id: str) -> bool:
        """Whether the conversation ever showed a question of this interaction."""
        cursor = 0
        while True:
            page = await self._events.read_range(
                conversation_id, after=cursor, limit=self._page_size
            )
            for record in page:
                payload = record.get("payload_public")
                if (
                    record.get("kind") == _HITL_REQUEST
                    and isinstance(payload, dict)
                    and payload.get("interaction_id") == interaction_id
                ):
                    return True
            last = max((int(r.get("room_seq") or 0) for r in page), default=cursor)
            if len(page) < self._page_size or last <= cursor:
                return False
            cursor = last

    async def _read_new(
        self,
        conversation_id: str,
        correlation_id: str,
        outcome: CorrelatedOutcome,
        until: int | None = None,
    ) -> None:
        while True:
            cursor = outcome.last_seq
            limit = (
                self._page_size
                if until is None
                else min(self._page_size, until - cursor)
            )
            if limit <= 0:
                return
            records = await self._events.read_range(
                conversation_id, after=cursor, limit=limit
            )
            for record in records:
                if until is not None and int(record.get("room_seq") or 0) > until:
                    # Records skip the missing seqs; a later one is past the bound.
                    return
                outcome.absorb(record, correlation_id)
            if len(records) < limit or outcome.last_seq <= cursor:
                return


__all__ = [
    "AskedQuestion",
    "CorrelatedOutcome",
    "QuestionTrack",
    "SessionWaiter",
    "question_kind",
]
