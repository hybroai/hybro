"""The waiter keeps the held question as an (interaction, round) pair (4.8, test 17)."""

from __future__ import annotations

from typing import Any

from session.projection import resolve_state
from session.waiter import CorrelatedOutcome

CR = "cr-1"


def _question(action: str, interaction_id: str = "inter-1", round: int = 0):
    payload: dict[str, Any] = {
        "client_request_id": CR,
        "run_id": "run-1",
        "interaction_id": interaction_id,
        "request_ids": ["q1"],
        "action": action,
    }
    if round:
        payload["round"] = round
    return {"kind": "client_question", "room_seq": 1, "payload_public": payload}


def _run_event(event_type: str, payload: dict[str, Any] | None = None):
    return {
        "kind": "run_event",
        "room_seq": 1,
        "payload_public": {
            "type": event_type,
            "run_id": "run-1",
            "correlation_id": CR,
            "payload": payload or {},
        },
    }


def _outcome(*records) -> CorrelatedOutcome:
    outcome = CorrelatedOutcome()
    for record in [_run_event("run_started"), *records]:
        outcome.absorb(record, CR)
    return outcome


def _state(outcome: CorrelatedOutcome) -> str:
    return resolve_state(outcome, closed=False)[0]


def test_replied_of_the_held_pair_maps_the_step_to_working():
    outcome = _outcome(_question("held"), _question("replied"))

    assert _state(outcome) == "working"
    assert outcome.client_questions == {"inter-1": "replied"}


def test_a_round_one_hold_before_the_round_zero_reply_keeps_waiting():
    outcome = _outcome(
        _question("held"), _question("held", round=1), _question("replied")
    )

    assert _state(outcome) == "waiting_on_client"
    assert outcome.client_questions == {"inter-1": "held"}
    assert outcome.client_question_rounds == {"inter-1": 1}


def test_a_new_question_held_before_the_reply_keeps_waiting():
    outcome = _outcome(
        _question("held"),
        _question("held", "inter-2", round=1),
        _question("replied"),
    )

    assert _state(outcome) == "waiting_on_client"
    assert outcome.client_questions == {"inter-1": "replied", "inter-2": "held"}


def test_a_pass_on_clears_only_its_own_round():
    outcome = _outcome(
        _question("held"), _question("held", round=1), _question("passed_on")
    )

    assert _state(outcome) == "waiting_on_client"

    outcome.absorb(_question("passed_on", round=1), CR)

    assert _state(outcome) == "working"


def test_run_waiting_input_and_the_settlement_clear_the_pair():
    waiting = _outcome(_question("held"), _run_event("run_waiting_input"))
    assert _state(waiting) == "waiting_on_owner"
    # A late reply of the cleared pair changes nothing.
    waiting.absorb(_question("replied"), CR)
    assert _state(waiting) == "waiting_on_owner"

    settled = _outcome(
        _question("held"), _run_event("run_settled", {"status": "completed"})
    )
    assert _state(settled) == "completed"
    assert settled.held_question is None


def test_a_reply_with_another_client_request_id_is_not_absorbed():
    outcome = _outcome(_question("held"))
    record = _question("replied")
    record["payload_public"]["client_request_id"] = "cr-other"

    outcome.absorb(record, CR)

    assert _state(outcome) == "waiting_on_client"
