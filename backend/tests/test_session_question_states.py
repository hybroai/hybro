"""The question states a Step read lists, from its log and its Run.

The statuses come from the same log scan as the Step's state; a held or
passing-on question also reads the pass on its Run recorded, which may be
ahead of the log.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from common.dto.hitl import ClientQuestion, PassOnStage
from models.session import SessionStepStatus
from session.client_questions import (
    ClientQuestions,
    _agent_question,
    client_may_read,
)
from session.models import SessionStepRecord
from session.waiter import CorrelatedOutcome, QuestionTrack
from tests.test_session_client_questions import Grants
from tests.test_session_facade import CI, OWNER, make_harness

STEP = "cr-1"
T0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


class FailingGrants:
    def __init__(self) -> None:
        self.fail = False
        self.reads = 0

    async def may_answer_permission_questions(self, client):
        self.reads += 1
        if self.fail:
            raise RuntimeError("clients down")
        return False


class Log:
    def __init__(self, h) -> None:
        self.h = h
        self.count = 0

    async def _append(self, kind: str, payload: dict[str, Any]) -> int:
        self.count += 1
        appended = await self.h.events.append(
            conversation_id="conv-1",
            kind=kind,
            payload_public=payload,
            event_id=f"evt-{self.count}",
            ts=T0 + timedelta(seconds=self.count),
        )
        return appended.room_seq

    async def run_event(self, event_type: str, payload=None, *, run_id="run-1"):
        return await self._append(
            "run_event",
            {
                "type": event_type,
                "run_id": run_id,
                "correlation_id": STEP,
                "payload": payload or {},
            },
        )

    async def client(
        self,
        action: str,
        *,
        question: str = "inter-1",
        round: int = 0,
        run_id: str | None = "run-1",
        revision: int | None = 1,
    ):
        payload: dict[str, Any] = {
            "client_request_id": STEP,
            "interaction_id": question,
            "request_ids": ["q1"],
            "action": action,
            "round": round,
        }
        if run_id is not None:
            payload["run_id"] = run_id
        if revision is not None:
            payload["interaction_revision"] = revision
        return await self._append("client_question", payload)

    async def request(
        self,
        *,
        question: str = "inter-1",
        item: str = "q1",
        source: str = "agent",
        prompt_type: str = "text",
    ):
        return await self._append(
            "hitl_request",
            {
                "client_request_id": STEP,
                "run_id": "run-1",
                "interaction_id": question,
                "request_id": item,
                "source": source,
                "prompt": "Which city?",
                "prompt_type": prompt_type,
            },
        )

    async def waiting(self, question: str = "inter-1"):
        return await self.run_event("run_waiting_input", {"interaction_id": question})

    async def response(
        self,
        status: str = "responded",
        *,
        question: str = "inter-1",
        answered_by: str | None = "owner",
        answer_text: str | None = None,
    ):
        return await self._append(
            "hitl_response",
            {
                "client_request_id": STEP,
                "run_id": "run-1",
                "interaction_id": question,
                "request_id": "q1",
                "status": status,
                "answered_by": answered_by,
                "answer_text": answer_text,
            },
        )


async def _harness(*, grants=None, agent_questions: str = "client"):
    h = make_harness(grants=grants or Grants(False))
    await h.send(client=CI, agent_questions=agent_questions)
    return h, Log(h)


async def _read(h) -> SessionStepStatus:
    return await h.facade.step_status("sess-1", STEP, owner=OWNER, client=CI)


def _states(status: SessionStepStatus) -> list[tuple[Any, ...]]:
    return [
        (item.question_id, item.status, item.round, item.decision, item.answered_by)
        for item in status.question_states
    ]


def _stage(stage: str, round_: int = 0, question: str = "inter-1") -> PassOnStage:
    return PassOnStage(interaction_id=question, round=round_, stage=stage)


# -- Section 6: one snapshot of the log gives the state and the statuses ------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "end"), [("Reject", "rejected"), ("Approve", "completed")]
)
async def test_a_rule_s_ask_decision_reads_before_and_after_the_run_resumes(
    decision, end
):
    h, log = await _harness(grants=Grants(True))
    await log.run_event("run_started")
    await log.request(source="system", prompt_type="approval")
    await log.waiting()
    assert _states(await _read(h)) == [("inter-1", "with_owner", 0, None, None)]
    await log.response(answer_text=decision)
    answered = [("inter-1", "answered", 0, decision.lower(), "owner")]

    before = await _read(h)
    assert (before.state, _states(before)) == ("waiting_on_owner", answered)
    await log.run_event("run_resumed", {"interaction_id": "inter-1"})
    resumed = await _read(h)
    assert (resumed.state, _states(resumed)) == ("working", answered)
    settlement: dict[str, Any] = {"status": "completed"}
    if decision == "Reject":
        settlement = {"status": "canceled", "cancellation_code": "owner_refused"}
    await log.run_event("run_settled", settlement)
    ended = await _read(h)

    assert (ended.state, _states(ended)) == (end, answered)
    assert ended.question_states[0].asked_by == "system"
    assert h.approvals.pass_on_stage_calls == []


@pytest.mark.asyncio
async def test_a_passed_on_question_reads_each_stage_from_the_log():
    h, log = await _harness()
    await log.run_event("run_started")
    held = await log.client("held")
    read = await _read(h)
    assert (read.state, _states(read)) == (
        "waiting_on_client",
        [("inter-1", "held", 0, None, None)],
    )
    assert read.question_states[0].seq == held
    assert read.question_states[0].at == T0 + timedelta(seconds=2)
    passed = await log.client("passed_on")
    read = await _read(h)
    assert (read.state, _states(read)) == (
        "working",
        [("inter-1", "passing_on", 0, None, None)],
    )
    assert read.question_states[0].seq == passed
    await log.request()
    assert _states(await _read(h))[0][1] == "passing_on"
    await log.waiting()
    read = await _read(h)
    assert (read.state, _states(read)) == (
        "waiting_on_owner",
        [("inter-1", "passed_on", 0, None, None)],
    )
    await log.response(answered_by="owner", answer_text="Rome")

    read = await _read(h)

    assert _states(read) == [("inter-1", "answered", 0, None, "owner")]
    assert "Rome" not in read.model_dump_json()


@pytest.mark.asyncio
async def test_a_reply_then_a_re_ask_reads_the_new_round():
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")
    await log.client("replied")
    assert _states(await _read(h)) == [("inter-1", "replied", 0, None, None)]

    await log.client("held", round=1)
    read = await _read(h)

    assert (read.state, _states(read)) == (
        "waiting_on_client",
        [("inter-1", "held", 1, None, None)],
    )


# -- Who may read it --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rule_s_ask_is_listed_only_with_the_grant():
    without, log = await _harness(grants=Grants(False))
    await log.run_event("run_started")
    await log.request(source="system", prompt_type="approval")
    await log.waiting()
    assert (await _read(without)).question_states == []

    granted, log = await _harness(grants=Grants(True))
    await log.run_event("run_started")
    await log.request(source="system", prompt_type="approval")
    await log.waiting()
    assert _states(await _read(granted)) == [("inter-1", "with_owner", 0, None, None)]


@pytest.mark.asyncio
async def test_a_failed_grant_read_lists_the_held_tracks_and_is_partial(caplog):
    grants = FailingGrants()
    h, log = await _harness(grants=grants)
    await log.run_event("run_started")
    await log.request(question="rule", source="system", prompt_type="approval")
    await log.waiting(question="rule")
    await log.response(question="rule", answer_text="Approve")
    await log.client("held")
    grants.fail = True

    with caplog.at_level(logging.WARNING):
        read = await _read(h)

    assert _states(read) == [("inter-1", "held", 0, None, None)]
    assert read.question_states_partial is True
    assert "session_answer_grant_read_failed" in caplog.text


@pytest.mark.asyncio
async def test_no_grant_is_read_when_no_track_needs_it():
    grants = Grants(True)
    h, log = await _harness(grants=grants)
    grants.reads = 0
    await log.run_event("run_started")
    await log.client("held")

    await h.facade.cancel_step("sess-1", STEP, owner=OWNER, client=CI)

    assert grants.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt_types",
    [["text"], ["approval", "text"], ["authentication"]],
    ids=["information", "mixed", "sign-in"],
)
async def test_a_question_published_without_a_hold_is_listed_only_as_permission(
    prompt_types,
):
    h, log = await _harness(grants=Grants(True))
    await log.run_event("run_started")
    for index, prompt_type in enumerate(prompt_types):
        await log.request(item=f"q{index}", prompt_type=prompt_type)
    await log.waiting()

    assert (await _read(h)).question_states == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kinds",
    [{"information"}, {"permission", "information"}, {"sign_in"}],
    ids=["information", "mixed", "sign-in"],
)
async def test_a_question_the_grant_cannot_show_reads_no_grant(kinds):
    """Only a question that is not held and asks only permission needs the
    grant; any other is left out whatever the grant says, so a grant outage
    does not mark the states partial."""
    grants = FailingGrants()
    grants.fail = True

    async def no_stages(conversation_id, run_id, questions):
        return []

    outcome = CorrelatedOutcome()
    outcome.question_tracks = {
        "held": QuestionTrack(
            "held",
            kinds={"information"},
            client_held=True,
            status="held",
            run_id="run-1",
            revision=1,
        ),
        "inter-1": QuestionTrack("inter-1", kinds=kinds, status="with_owner"),
    }
    questions = ClientQuestions(
        approvals=SimpleNamespace(get_pass_on_stages=no_stages), grants=grants
    )

    read = await questions.states(
        SimpleNamespace(
            session_id="sess-1", conversation_id="conv-1", agent_questions="client"
        ),
        outcome,
        client=CI,
    )

    assert [(state.question_id, state.status) for state in read.states] == [
        ("held", "held")
    ]
    assert read.partial is False
    assert grants.reads == 0


@pytest.mark.asyncio
async def test_a_session_whose_owner_takes_questions_gets_no_list():
    h, log = await _harness(grants=Grants(True), agent_questions="owner")
    await log.run_event("run_started")
    await log.request(source="system", prompt_type="approval")
    await log.waiting()
    await log.response(answer_text="Reject")

    read = await _read(h)

    assert read.question_states == []
    assert read.question_states_partial is False


@pytest.mark.parametrize(
    ("member_kinds", "held_kinds", "granted", "listed"),
    [
        (["questionnaire"], ["questionnaire"], False, True),
        (["policy_decision"], ["policy_decision"], False, True),
        (["auth_challenge"], ["auth_challenge"], False, True),
        (["policy_decision"], [], True, True),
        (["policy_decision"], [], False, False),
        (["questionnaire"], [], True, False),
        (["auth_challenge"], [], True, False),
        (["policy_decision", "questionnaire"], [], True, False),
    ],
)
def test_one_rule_decides_the_questions_and_the_question_states(
    member_kinds, held_kinds, granted, listed
):
    """A row of the ``questions`` list and a track of ``question_states``
    built from the same question are listed by the same rule."""
    from session.client_questions import _KIND

    row = ClientQuestion(
        interaction_id="inter-1",
        interaction_revision=1,
        call_record_id="call-1",
        member_kinds=member_kinds,
        items=[],
        run_id="run-1",
        user_message_id="msg-1",
        run_client_question_kinds=held_kinds,
        held=bool(held_kinds),
        published=not held_kinds,
    )
    step = SessionStepRecord(
        session_id="sess-1",
        step_id=STEP,
        user_message_id="msg-1",
        agent_id="agent-1",
        event_seq=0,
        sent_at=datetime(2026, 12, 11, tzinfo=UTC),
    )
    track = QuestionTrack(
        "inter-1",
        kinds={_KIND[kind] for kind in member_kinds},
        client_held=bool(held_kinds),
        status="held" if held_kinds else "with_owner",
    )

    assert (_agent_question(row, step, granted) is not None) is listed
    assert (
        client_may_read(track.kinds, held=track.client_held, granted=granted) is listed
    )


# -- The pass on stage from the Run -----------------------------------------


@pytest.mark.asyncio
async def test_a_pass_on_the_run_recorded_reads_passing_on_before_the_log():
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held", revision=3)
    h.approvals.pass_on_stages = [_stage("passing_on")]

    read = await _read(h)

    assert _states(read) == [("inter-1", "passing_on", 0, None, None)]
    assert (read.question_states[0].seq, read.question_states[0].at) == (None, None)
    assert read.state == "waiting_on_client"
    assert h.approvals.pass_on_stage_calls == [("conv-1", "run-1", [("inter-1", 3)])]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["held", "passed_on"])
async def test_a_canceled_stage_cancels_a_held_or_passing_on_track(action):
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")
    if action == "passed_on":
        await log.client("passed_on")
    h.approvals.pass_on_stages = [_stage("canceled")]

    read = await _read(h)

    assert _states(read) == [("inter-1", "canceled", 0, None, None)]
    assert read.question_states[0].seq is None


@pytest.mark.asyncio
async def test_a_passing_on_stage_leaves_a_passing_on_track_at_its_record():
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")
    passed = await log.client("passed_on")
    h.approvals.pass_on_stages = [_stage("passing_on")]

    read = await _read(h)

    assert _states(read) == [("inter-1", "passing_on", 0, None, None)]
    assert read.question_states[0].seq == passed


@pytest.mark.asyncio
@pytest.mark.parametrize("round_", [0, 2], ids=["earlier", "later"])
async def test_a_stage_of_another_round_is_ignored(round_):
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")
    await log.client("replied")
    await log.client("held", round=1)
    h.approvals.pass_on_stages = [_stage("canceled", round_)]

    assert _states(await _read(h)) == [("inter-1", "held", 1, None, None)]


@pytest.mark.asyncio
async def test_the_log_ahead_of_the_run_stands():
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")
    await log.client("passed_on")
    await log.request()
    await log.waiting()
    h.approvals.pass_on_stages = [_stage("canceled")]

    assert _states(await _read(h)) == [("inter-1", "passed_on", 0, None, None)]
    assert h.approvals.pass_on_stage_calls == []


@pytest.mark.asyncio
async def test_the_run_id_comes_from_the_held_record_before_any_run_event():
    h, log = await _harness()
    await log.client("held", run_id="run-7")
    h.approvals.pass_on_stages = [_stage("passing_on")]

    read = await _read(h)

    assert _states(read) == [("inter-1", "passing_on", 0, None, None)]
    assert h.approvals.pass_on_stage_calls == [("conv-1", "run-7", [("inter-1", 1)])]


@pytest.mark.asyncio
async def test_no_run_id_reads_partial_and_logged(caplog):
    h, log = await _harness()
    await log.client("held", run_id=None)

    with caplog.at_level(logging.WARNING):
        read = await _read(h)

    assert _states(read) == [("inter-1", "held", 0, None, None)]
    assert read.question_states_partial is True
    assert h.approvals.pass_on_stage_calls == []
    assert "session_questions_read_failed" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_run_read_is_partial_and_logged(caplog):
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")
    h.approvals.pass_on_stages_error = RuntimeError("store down")

    with caplog.at_level(logging.WARNING):
        read = await _read(h)
        canceled = await h.facade.cancel_step("sess-1", STEP, owner=OWNER, client=CI)

    assert _states(read) == [("inter-1", "held", 0, None, None)]
    assert read.question_states_partial is True
    assert canceled.question_states_partial is True
    assert canceled.question_states[0].status == "held"
    assert "session_questions_read_failed" in caplog.text
    assert "store down" not in caplog.text


@pytest.mark.asyncio
async def test_the_cancel_route_carries_the_question_states():
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")

    status = await h.facade.cancel_step("sess-1", STEP, owner=OWNER, client=CI)

    assert status.state == "failed"
    assert _states(status) == [("inter-1", "held", 0, None, None)]


@pytest.mark.asyncio
async def test_two_questions_merge_in_one_run_read():
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held", question="inter-1")
    await log.client("held", question="inter-2", revision=2)
    h.approvals.pass_on_stages = [
        _stage("passing_on", question="inter-2"),
        _stage("canceled", question="inter-1"),
    ]

    read = await _read(h)

    assert _states(read) == [
        ("inter-1", "canceled", 0, None, None),
        ("inter-2", "passing_on", 0, None, None),
    ]
    assert h.approvals.pass_on_stage_calls == [
        ("conv-1", "run-1", [("inter-1", 1), ("inter-2", 2)])
    ]


@pytest.mark.asyncio
async def test_an_empty_list_and_no_partial_are_left_out_of_the_json():
    h, log = await _harness()
    await log.run_event("run_started")

    body = (await _read(h)).model_dump(mode="json")

    assert "question_states" not in body
    assert "question_states_partial" not in body


# -- The ended step_state event -----------------------------------------------


async def _ended_frames(h, *, after: int = 0) -> list[Any]:
    async def current() -> bool:
        return True

    stream = await h.facade.follow(
        "sess-1", after=after, still_current=current, owner=OWNER, client=CI
    )
    frames = stream.frames()
    out = []
    async for frame in frames:
        if frame.event == "step_state":
            out.append(frame)
            if "text" in frame.data:
                break
        if len(out) > 10:
            break
    await frames.aclose()
    return out


@pytest.mark.asyncio
async def test_a_canceled_pass_on_reads_canceled_before_in_and_after_the_end():
    h, log = await _harness()
    await log.run_event("run_started")
    await log.client("held")
    h.approvals.pass_on_stages = [_stage("canceled")]
    canceled = [("inter-1", "canceled", 0, None, None)]
    assert _states(await _read(h)) == canceled
    settled_at = await log.run_event(
        "run_settled", {"status": "canceled", "cancellation_code": "user_requested"}
    )
    # A record after the end: the ended event reads only up to its own.
    await log.client("held", question="inter-9")

    frames = await _ended_frames(h)

    started, ended = frames[0], frames[-1]
    # Only an ended step_state carries the list.
    assert all("question_states" not in frame.data for frame in frames[:-1])
    assert started.data["state"] == "working"
    assert ended.id == settled_at
    assert [
        (item["question_id"], item["status"], item["seq"])
        for item in ended.data["question_states"]
    ] == [("inter-1", "canceled", None)]
    assert _states(await _read(h))[0] == canceled[0]


@pytest.mark.asyncio
async def test_a_failed_run_read_on_the_ended_event_is_partial(caplog):
    h, log = await _harness()
    await log.run_event("run_started")
    held = await log.client("held")
    await log.run_event("run_settled", {"status": "failed"})
    h.approvals.pass_on_stages_error = RuntimeError("store down")

    with caplog.at_level(logging.WARNING):
        frames = await _ended_frames(h)

    ended = frames[-1]
    assert ended.data["question_states_partial"] is True
    assert [
        (item["status"], item["seq"]) for item in ended.data["question_states"]
    ] == [("held", held)]
    assert "session_questions_read_failed" in caplog.text


@pytest.mark.asyncio
async def test_an_ended_event_with_no_held_question_reads_no_run():
    h, log = await _harness(grants=Grants(True))
    await log.run_event("run_started")
    await log.request(source="system", prompt_type="approval")
    await log.waiting()
    await log.response(answer_text="Reject")
    await log.run_event("run_resumed", {"interaction_id": "inter-1"})
    await log.run_event(
        "run_settled", {"status": "canceled", "cancellation_code": "owner_refused"}
    )

    ended = (await _ended_frames(h))[-1]

    assert ended.data["state"] == "rejected"
    assert [
        (item["status"], item["decision"]) for item in ended.data["question_states"]
    ] == [("answered", "reject")]
    assert h.approvals.pass_on_stage_calls == []
