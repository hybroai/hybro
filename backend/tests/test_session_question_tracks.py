"""Each question's status, projected from a Step's stretch of the room log.

A track holds one question's latest round. Its status moves only forward
within a round, the first terminal record of a round counts, and a later
round starts over.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from session.waiter import CorrelatedOutcome, QuestionTrack

CR = "cr-1"
Q = "inter-1"
T0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


class Log:
    """Records in log order, each with its own seq and time."""

    def __init__(self) -> None:
        self.seq = 0

    def _record(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.seq += 1
        return {
            "kind": kind,
            "room_seq": self.seq,
            "ts": (T0 + timedelta(seconds=self.seq)).isoformat(),
            "payload_public": payload,
        }

    def client(
        self,
        action: str,
        *,
        round: int = 0,
        question: str = Q,
        cr: str = CR,
        revision: int = 1,
    ) -> dict[str, Any]:
        return self._record(
            "client_question",
            {
                "client_request_id": cr,
                "run_id": "run-1",
                "interaction_id": question,
                "interaction_revision": revision,
                "request_ids": ["q1"],
                "action": action,
                "round": round,
            },
        )

    def request(
        self,
        *,
        question: str = Q,
        item: str = "q1",
        source: str = "agent",
        prompt_type: str = "text",
        cr: str = CR,
    ) -> dict[str, Any]:
        return self._record(
            "hitl_request",
            {
                "client_request_id": cr,
                "run_id": "run-1",
                "interaction_id": question,
                "request_id": item,
                "source": source,
                "prompt": "Which city?",
                "prompt_type": prompt_type,
            },
        )

    def response(
        self,
        status: str = "responded",
        *,
        question: str = Q,
        item: str = "q1",
        answered_by: str | None = "owner",
        answer_text: str | None = None,
        cr: str = CR,
    ) -> dict[str, Any]:
        return self._record(
            "hitl_response",
            {
                "client_request_id": cr,
                "run_id": "run-1",
                "interaction_id": question,
                "request_id": item,
                "status": status,
                "answered_by": answered_by if status == "responded" else None,
                "answer_text": answer_text,
            },
        )

    def run_event(
        self, event_type: str, *, question: str | None = Q, cr: str = CR
    ) -> dict[str, Any]:
        inner: dict[str, Any] = {}
        if question is not None:
            inner["interaction_id"] = question
        return self._record(
            "run_event",
            {
                "type": event_type,
                "run_id": "run-1",
                "correlation_id": cr,
                "payload": inner,
            },
        )


def _tracks(*records: dict[str, Any]) -> dict[str, QuestionTrack]:
    outcome = CorrelatedOutcome()
    for record in records:
        outcome.absorb(record, CR)
    return outcome.question_tracks


def _track(*records: dict[str, Any]) -> QuestionTrack:
    [track] = _tracks(*records).values()
    return track


def _view(track: QuestionTrack) -> tuple[Any, ...]:
    return (track.status, track.round, track.decision, track.answered_by)


def test_a_passed_on_question_moves_from_held_to_answered():
    log = Log()
    held = log.client("held")
    assert _view(_track(held)) == ("held", 0, None, None)
    passed = log.client("passed_on")
    assert _view(_track(held, passed)) == ("passing_on", 0, None, None)
    request = log.request()
    assert _view(_track(held, passed, request)) == ("passing_on", 0, None, None)
    waiting = log.run_event("run_waiting_input")
    track = _track(held, passed, request, waiting)
    assert _view(track) == ("passed_on", 0, None, None)
    assert (track.seq, track.at) == (waiting["room_seq"], T0 + timedelta(seconds=4))
    answered = log.response(answered_by="owner", answer_text=None)

    track = _track(held, passed, request, waiting, answered)

    assert _view(track) == ("answered", 0, None, "owner")
    assert track.seq == answered["room_seq"]
    assert track.asked_by == "agent"
    assert track.kinds == {"information"}
    assert track.client_held
    assert (track.run_id, track.revision) == ("run-1", 1)


def test_a_publication_cut_between_two_items_is_still_passing_on():
    log = Log()
    track = _track(
        log.client("held"),
        log.client("passed_on"),
        log.request(item="q1"),
        log.request(item="q2"),
    )

    assert track.status == "passing_on"


@pytest.mark.parametrize("decision", ["Reject", "Approve"])
def test_a_rule_s_ask_reads_with_owner_then_its_decision(decision):
    log = Log()
    request = log.request(source="system", prompt_type="approval")
    track = _track(request)
    assert (track.status, track.asked_by, track.client_held) == (
        None,
        "system",
        False,
    )
    assert track.kinds == {"permission"}
    waiting = log.run_event("run_waiting_input")
    assert _track(request, waiting).status == "with_owner"
    response = log.response(answer_text=decision)
    expected = ("answered", 0, decision.lower(), "owner")
    assert _view(_track(request, waiting, response)) == expected

    resumed = log.run_event("run_resumed")
    track = _track(request, waiting, response, resumed)

    assert _view(track) == expected
    assert track.seq == response["room_seq"]


def test_no_decision_for_an_agent_question_or_other_text():
    log = Log()
    agent = _track(
        log.request(prompt_type="approval"),
        log.run_event("run_waiting_input"),
        log.response(answer_text="Approve"),
    )
    assert (agent.status, agent.decision) == ("answered", None)
    log = Log()
    other = _track(
        log.request(source="system", prompt_type="approval"),
        log.run_event("run_waiting_input"),
        log.response(answer_text="Maybe"),
    )
    assert (other.status, other.decision) == ("answered", None)


def test_a_client_s_answer_reads_answered_by_the_client():
    log = Log()
    track = _track(
        log.client("held"),
        log.client("passed_on"),
        log.request(),
        log.run_event("run_waiting_input"),
        log.response(answered_by="client"),
    )

    assert _view(track) == ("answered", 0, None, "client")


@pytest.mark.parametrize(
    ("status", "expected"),
    [("canceled", "canceled"), ("error", "canceled"), ("expired", "expired")],
)
def test_a_question_that_ended_unanswered(status, expected):
    log = Log()
    track = _track(
        log.client("held"),
        log.client("passed_on"),
        log.request(),
        log.run_event("run_waiting_input"),
        log.response(status),
    )

    assert _view(track) == (expected, 0, None, None)


def test_a_reply_then_a_re_ask_opens_a_new_round():
    log = Log()
    held = log.client("held")
    replied = log.client("replied")
    assert _view(_track(held, replied)) == ("replied", 0, None, None)
    re_ask = log.client("held", round=1)
    late = log.client("replied")

    track = _track(held, replied, re_ask, late)

    assert _view(track) == ("held", 1, None, None)
    assert track.seq == re_ask["room_seq"]


def test_a_new_round_resets_the_outcome():
    log = Log()
    track = _track(
        log.request(prompt_type="approval"),
        log.run_event("run_waiting_input"),
        log.response(answered_by="client"),
        log.client("held", round=1),
    )

    assert _view(track) == ("held", 1, None, None)


def test_duplicates_change_nothing():
    log = Log()
    records = [
        log.client("held"),
        log.client("passed_on"),
        log.request(),
        log.run_event("run_waiting_input"),
        log.response(answered_by="owner"),
    ]
    once = _track(*records)

    for index in range(len(records)):
        prefix = records[: index + 1]
        # The record repeated at once, and again at the end of the log.
        assert _view(_track(*prefix, records[index])) == _view(_track(*prefix))
        twice = _track(*prefix, *records[index:], records[index])
        assert (_view(twice), twice.seq) == (_view(once), once.seq)
    assert _view(once) == ("answered", 0, None, "owner")


def test_a_status_never_moves_back():
    log = Log()
    track = _track(
        log.client("held"),
        log.client("passed_on"),
        log.request(),
        log.run_event("run_waiting_input"),
        log.response("expired"),
        log.request(),
        log.client("passed_on"),
        log.client("held"),
        log.run_event("run_waiting_input"),
    )

    assert track.status == "expired"


def test_the_first_terminal_response_of_a_round_counts():
    log = Log()
    first = log.response(item="q1", answered_by="client")
    track = _track(
        log.request(item="q1", prompt_type="approval"),
        log.request(item="q2", prompt_type="approval"),
        log.run_event("run_waiting_input"),
        first,
        log.response("canceled", item="q2"),
    )

    assert _view(track) == ("answered", 0, None, "client")
    assert track.seq == first["room_seq"]


def test_records_of_another_step_are_ignored():
    log = Log()
    tracks = _tracks(
        log.client("held", cr="other"),
        log.request(cr="other"),
        log.run_event("run_waiting_input", cr="other"),
        log.response(cr="other"),
    )

    assert tracks == {}


def test_tracks_keep_the_order_first_seen():
    log = Log()
    tracks = _tracks(
        log.client("held", question="b"),
        log.request(question="a", source="system", prompt_type="approval"),
        log.client("held", question="c"),
    )

    assert list(tracks) == ["b", "a", "c"]


def test_a_waiting_input_naming_another_question_changes_nothing():
    log = Log()
    track = _track(
        log.client("held"),
        log.client("passed_on"),
        log.run_event("run_waiting_input", question="other"),
    )

    assert track.status == "passing_on"


@pytest.mark.parametrize(
    ("prompt_types", "kinds"),
    [
        (["authentication"], {"sign_in"}),
        (["single_choice", "text"], {"information"}),
        (["approval", "text"], {"permission", "information"}),
    ],
)
def test_kinds_come_from_the_prompt_types(prompt_types, kinds):
    log = Log()
    track = _track(
        *[
            log.request(item=f"q{index}", prompt_type=prompt_type)
            for index, prompt_type in enumerate(prompt_types)
        ]
    )

    assert track.kinds == kinds
