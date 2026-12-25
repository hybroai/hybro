"""One turn as Steps, end to end through ``accept`` (plan section 14.2).

Each scenario sends through the rig's test route into the app's bundled
orchestrator, which calls the app's own client routes; the model is the
scripted gateway. The common checks are ``checks.finished``.
"""

from __future__ import annotations

import asyncio
import secrets
import time

import pytest

from llm_gateway.errors import ProviderNotConfigured
from tests.chat_scenarios.checks import (
    finished,
    marker,
    tool_results,
    user_texts,
    with_message,
)
from tests.chat_scenarios.rig import Concurrency

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="module"),
]

# The profiles' limits (execution/orchestrator/profiles.py): ``fast`` runs at
# most 3 calls at once and 10 calls a turn, ``ultimate`` 4 at once.
PARALLEL = {"direct": 3, "supervisor": 4}
FAST_MAX_AGENT_CALLS = 10
FAST_MAX_MODEL_TURNS = 12


async def _send(rig, room_id, text, **options):
    request_id = options.pop("client_request_id", None) or secrets.token_hex(8)
    ack = await rig.send(room_id, text, client_request_id=request_id, **options)
    assert ack["success"] is True, ack
    return request_id, ack


async def _step(rig, session_id, step_id):
    response = await rig.owner.get(f"{rig.api_url}/sessions/{session_id}/steps")
    response.raise_for_status()
    steps = [s for s in response.json()["steps"] if s["step_id"] == step_id]
    return steps[0] if steps else None


async def _until(predicate, seconds=30.0):
    deadline = time.monotonic() + seconds
    while True:
        value = await predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not hold in time")
        await asyncio.sleep(0.1)


# -- streamed text --------------------------------------------------------------


async def test_streamed_text_is_one_message_of_the_deltas(rig):
    agent_id, agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("text")

    request_id, ack = await _send(rig, room_id, f"hi {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    assert done.turn["reason"] == "completed"
    # scripts.py's deltas, joined.
    answer = done.answer()
    assert answer is not None
    assert answer["message_content"]["message_text"] == "Hello, world."
    assert done.turn["memory_answer_text"] == "Hello, world."
    assert done.types().count("message_end") == 1
    assert done.types()[0] == "run_started"
    assert done.types()[-1] == "run_settled"
    assert done.statuses() == ["processing", "processing", "completed"]
    assert [m["message_id"] for m in done.messages] == [
        ack["message_id"],
        answer["message_id"],
    ]
    assert agent.received == []
    (request,) = done.requests
    assert user_texts(request) == [f"hi {tag}"]
    assert done.snapshot["turns"][0]["state"] == "completed"


# -- one call ---------------------------------------------------------------------


async def test_one_call_stores_its_step_and_shows_the_reply(rig):
    agent_id, agent = await rig.add_agent(reply="the reply")
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")

    request_id, _ack = await _send(rig, room_id, f"go {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    (call,) = done.turn["calls"]
    assert call["step_state"] == "completed"
    assert call["send_body"] == {
        "session_id": done.turn["session_id"],
        "agent_id": agent_id,
        "text": with_message("first task", f"go {tag}"),
        "client_request_id": f"{done.turn['turn_id']}:0",
    }
    assert agent.received == [with_message("first task", f"go {tag}")]

    step = await _step(rig, done.turn["session_id"], call["step_id"])
    assert step["state"] == "completed"
    assert step["prompt"] == with_message("first task", f"go {tag}")

    (end,) = done.of_type("tool_execution_end")
    assert end["outcome"] == "completed"
    assert end["detail_available"] is True
    response = await rig.owner.get(
        f"{rig.api_url}/rooms/{room_id}/agent-calls/"
        f"{done.turn['turn_id']}/{call['call_id']}/detail"
    )
    assert response.status_code == 200, response.text
    assert "the reply" in response.text

    first, second = done.requests
    # The agent's tool, and the host's request_user_input (B5 plan 4.11).
    assert [tool["name"] for tool in first["tools"]] == [
        call["tool_name"],
        "request_user_input",
    ]
    (result,) = tool_results(second)
    assert result["content"].endswith("\nthe reply")
    assert result["is_error"] is False


# -- parallel batches -------------------------------------------------------------


@pytest.mark.parametrize("mode", ["direct", "supervisor"])
@pytest.mark.parametrize("count", [2, 3, 4])
async def test_a_parallel_batch_sends_every_call(rig, mode, count):
    agents = [await rig.add_agent(reply=f"reply {n}") for n in range(count)]
    room_id = await rig.create_room([agent_id for agent_id, _ in agents])
    tag = marker("call_each")

    request_id, _ack = await _send(rig, room_id, f"all {tag}", mode=mode)
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "completed"
    calls = done.turn["calls"]
    assert [call["step_state"] for call in calls] == ["completed"] * count
    stubs = dict(agents)
    for call in calls:
        assert stubs[call["agent_id"]].received == [
            with_message(call["arguments"]["task"], f"all {tag}")
        ]
    starts = [event["tool_call_id"] for event in done.of_type("tool_execution_start")]
    assert starts == [call["call_id"] for call in calls]
    assert starts == [f"inv_{done.turn['turn_id'][5:]}_{n}" for n in range(count)]


@pytest.mark.parametrize("mode", ["direct", "supervisor"])
async def test_a_batch_of_six_holds_at_most_the_profiles_parallel_calls(rig, mode):
    limit = PARALLEL[mode]
    shared = Concurrency()
    gates = [asyncio.Event() for _ in range(6)]
    agents = [
        await rig.add_agent(echo=True, gate=gate, shared=shared) for gate in gates
    ]
    room_id = await rig.create_room([agent_id for agent_id, _ in agents])
    tag = marker("call_each")

    request_id, _ack = await _send(rig, room_id, f"six {tag}", mode=mode)

    async def started(count):
        await _until(lambda: _true(len(shared.started) >= count))
        await asyncio.sleep(0.5)
        assert len(shared.started) == count
        assert shared.now <= limit

    await started(limit)
    assert shared.started == [
        with_message(f"task {n}", f"six {tag}") for n in range(limit)
    ]
    for position in range(6):
        # Tools are in agent-id order, so the task names its agent.
        task = shared.started[position]
        (stub,) = [stub for _, stub in agents if task in stub.started]
        stub.gate.set()
        await started(min(6, limit + position + 1))
    done = await finished(rig, room_id, request_id, tag)

    assert shared.most == limit
    assert shared.started == [with_message(f"task {n}", f"six {tag}") for n in range(6)]
    assert done.turn["status"] == "completed"


async def _true(value):
    return value


# -- a rejected call ----------------------------------------------------------------


async def test_an_unknown_tool_is_rejected_and_the_model_asked_again(rig):
    agent_id, agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("unknown_tool")

    request_id, _ack = await _send(rig, room_id, f"bad {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert agent.received == []
    assert done.turn["status"] == "completed"
    # No call starts; the model turn ends ``error`` and is retried.
    assert done.of_type("tool_execution_start") == []
    turn_ends = done.of_type("turn_end")
    assert [end["status"] for end in turn_ends] == ["error", "completed"]
    assert "retry_scheduled" in done.types()
    first, second = done.requests
    assert first["turn_id"] != second["turn_id"]
    assert _codes(second) == ["invalid_tool_call", "skipped_due_to_prior_rejection"]
    assert done.answer()["message_content"]["message_text"] == "Recovered."


def _codes(request) -> list[str | None]:
    """Each tool result's ``[agent error code: ...]`` line, as the model sees it
    (``execution/model_loop/transcript.py``)."""

    codes: list[str | None] = []
    for result in tool_results(request):
        found = [
            line[len("[agent error code: ") : -1]
            for line in result["content"].splitlines()
            if line.startswith("[agent error code: ")
        ]
        codes.append(found[0] if found else None)
    return codes


# -- rules ---------------------------------------------------------------------------


async def _rule(rig, agent_id, answer):
    response = await rig.owner.post(
        f"{rig.api_url}/rules", json={"agent_id": agent_id, "answer": answer}
    )
    assert response.status_code == 201, response.text
    return response.json()["rule_id"]


@pytest.mark.parametrize("answer", ["approve", "refuse"])
async def test_an_owner_ask_rule_waits_until_the_owner_answers(rig, answer):
    agent_id, agent = await rig.add_agent(reply="approved reply")
    rule_id = await _rule(rig, agent_id, "ask")
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, ack = await _send(rig, room_id, f"ask {tag}")

        async def shown():
            rows = await rig.rows(room_id)
            return [
                row["payload_public"]
                for row in rows
                if row["payload_public"].get("type") == "tool_execution_update"
            ]

        await _until(shown)
        turn = await rig.turn(room_id, request_id)
        (call,) = turn["calls"]
        step = await _step(rig, turn["session_id"], call["step_id"])
        assert step["state"] == "waiting_on_owner"
        assert agent.received == []
        # No card: the room goes on reading as running.
        assert await rig.cards(room_id) == []
        (active,) = await rig.active([room_id])
        assert (active["state"], active["trigger_message_id"]) == (
            "processing",
            ack["message_id"],
        )
        question = await rig.waiting_question(turn["session_id"])
        assert question["step_id"] == call["step_id"]
        assert question["text"].endswith(with_message("first task", f"ask {tag}"))
        response = await rig.decide(turn["session_id"], question["question_id"], answer)
        assert response.status_code == 200, response.text
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert done.turn["status"] == "completed"
    updates = [
        (update["status"], update["partial_result"])
        for update in done.of_type("tool_execution_update")
    ]
    waited = ("suspended", "Waiting for the owner's decision.")
    (end,) = done.of_type("tool_execution_end")
    assert updates == [waited, ("running", "")]
    if answer == "approve":
        assert agent.received == [with_message("first task", f"ask {tag}")]
        assert done.turn["calls"][0]["step_state"] == "completed"
        assert end["outcome"] == "completed"
    else:
        assert agent.received == []
        assert (end["outcome"], end["error_code"]) == ("failed", "agent_call_refused")
        assert _codes(done.requests[1]) == ["agent_call_refused"]


async def test_a_deny_rule_fails_the_call_with_no_retry(rig):
    agent_id, agent = await rig.add_agent()
    rule_id = await _rule(rig, agent_id, "deny")
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    try:
        request_id, _ack = await _send(rig, room_id, f"deny {tag}")
        done = await finished(rig, room_id, request_id, tag)
    finally:
        await rig.owner.delete(f"{rig.api_url}/rules/{rule_id}")

    assert agent.received == []
    assert done.of_type("tool_execution_start")
    (end,) = done.of_type("tool_execution_end")
    assert end["outcome"] == "failed"
    # execution/orchestrator/run_state.py's AGENT_CALL_DENIED.
    assert end["error_code"] == "agent_call_denied"
    # No declaration retry: one model turn for the call, one for the answer.
    assert "retry_scheduled" not in done.types()
    assert len(done.requests) == 2
    assert _codes(done.requests[1]) == ["agent_call_denied"]
    assert done.turn["status"] == "completed"


# -- budget -------------------------------------------------------------------------


async def test_the_call_budget_and_the_wrap_up(rig):
    agent_id, agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("budget")

    request_id, _ack = await _send(rig, room_id, f"many {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert len(agent.received) == FAST_MAX_AGENT_CALLS
    codes = _codes(done.requests[1])
    assert codes[:FAST_MAX_AGENT_CALLS] == [None] * FAST_MAX_AGENT_CALLS
    assert codes[FAST_MAX_AGENT_CALLS] == "tool_call_budget_exhausted"
    assert len(done.of_type("tool_execution_start")) == FAST_MAX_AGENT_CALLS
    # Past max_model_turns, one tool-less turn after the wrap-up notice.
    assert len(done.requests) == FAST_MAX_MODEL_TURNS + 1
    assert all(request["tools"] for request in done.requests[:-1])
    last = done.requests[-1]
    assert last["tools"] == []
    assert user_texts(last)[-1].startswith("[runtime:wrap_up] ")
    assert done.answer()["message_content"]["message_text"] == "Wrapped up."


# -- failures ---------------------------------------------------------------------


async def test_a_failed_agent_call_reaches_the_model_and_the_frame(rig):
    agent_id, agent = await rig.add_agent(fail="the agent broke")
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")

    request_id, _ack = await _send(rig, room_id, f"fail {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert agent.received == [with_message("first task", f"fail {tag}")]
    (end,) = done.of_type("tool_execution_end")
    assert end["outcome"] == "failed"
    (result,) = tool_results(done.requests[1])
    assert result["is_error"] is True
    assert end["error_code"] == "agent_failed"
    assert end["error_message"] == "The agent said: the agent broke"
    assert "[agent error code: agent_failed]" in result["content"]
    assert "the agent broke" in result["content"]
    assert "diagnostic only, not evidence" in result["content"]
    assert done.turn["status"] == "completed"


async def test_a_provider_retry_asks_the_model_twice_for_one_turn(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("retry")

    request_id, _ack = await _send(rig, room_id, f"retry {tag}")
    done = await finished(rig, room_id, request_id, tag)

    first, second = done.requests
    assert first["turn_id"] == second["turn_id"]
    assert (first["turn_index"], second["turn_index"]) == (0, 0)
    assert (first["attempt"], second["attempt"]) == (1, 2)
    assert done.turn["status"] == "completed"
    assert done.answer()["message_content"]["message_text"] == "After a retry."


async def test_used_up_provider_retries_fail_the_turn_with_ordered_run_events(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("retry_always")

    request_id, _ack = await _send(rig, room_id, f"retry always {tag}")
    # ``finished`` checks that the run events' seqs rise, run_settled's too.
    done = await finished(rig, room_id, request_id, tag)

    assert len(done.requests) > 1
    assert done.turn["status"] == "failed"
    assert done.run_events[-1]["type"] == "run_settled"
    assert done.statuses()[-1] == "failed"


async def test_no_model_provider_fails_the_turn(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("no_provider")

    request_id, _ack = await _send(rig, room_id, f"none {tag}")
    done = await finished(rig, room_id, request_id, tag)

    assert done.turn["status"] == "failed"
    assert done.turn["reason"] == "provider_not_configured"
    assert done.statuses()[-1] == "failed"
    assert done.answer() is None
    # The room shows the gateway's text, which points to Settings.
    text = str(ProviderNotConfigured("provider_not_configured"))
    (closing,) = [
        end for end in done.of_type("message_end") if end["disposition"] == "error"
    ]
    assert closing["error_summary"] == text
    (settled,) = done.of_type("run_settled")
    assert (settled["failure_code"], settled["error_summary"]) == (
        "provider_error",
        text,
    )


# -- scopes -------------------------------------------------------------------------


async def test_the_four_scopes_give_the_model_their_agents(rig):
    first_id, first = await rig.add_agent(name="First")
    second_id, second = await rig.add_agent(name="Second")
    outside_id, outside = await rig.add_agent(name="Outside")
    stubs = {first_id: first, second_id: second, outside_id: outside}
    room_id = await rig.create_room([first_id, second_id])
    response = await rig.owner.post(
        f"{rig.api_url}/agentGroups",
        json={"name": "Rig group", "agents": [second_id, outside_id]},
    )
    assert response.status_code == 200, response.text
    group = response.json()
    group_id = group.get("group_id") or (group.get("group") or {}).get("group_id")
    assert group_id, group

    async def run(scope, script, text="scope"):
        before = {agent_id: len(stub.received) for agent_id, stub in stubs.items()}
        tag = marker(script)
        request_id, _ack = await _send(rig, room_id, f"{text} {tag}", scope=scope)
        done = await finished(rig, room_id, request_id, tag)
        assert done.turn["status"] == "completed"
        request = done.requests[0]
        by_tool = {t["tool_name"]: t["agent_id"] for t in done.turn["tool_targets"]}
        offered = {
            by_tool[tool["name"]]
            for tool in request["tools"]
            if tool["name"] != "request_user_input"
        }
        called = {
            agent_id
            for agent_id, stub in stubs.items()
            if len(stub.received) > before[agent_id]
        }
        return offered, called, request

    # The chat page sends the editor's mention token with a mention scope.
    offered, called, request = await run(
        {"source": "mention", "agent_ids": [second_id]},
        "call_each",
        text=f"<@{second_id}|Second> scope",
    )
    assert offered == called == {second_id}
    # orchestrator_routing.py's _addressed_agents_note.
    assert "[Explicitly addressed by the user: Second]" in user_texts(request)[0]

    offered, called, request = await run({"source": "room_default"}, "call_each")
    assert offered == called == {first_id, second_id}
    assert "Explicitly addressed" not in user_texts(request)[0]

    offered, called, _request = await run(
        {"source": "saved_group", "group_id": group_id}, "call_each"
    )
    assert offered == called == {second_id, outside_id}

    # Every listed agent of the owner: tools only, as the module's rig lists
    # every agent its earlier scenarios registered.
    offered, called, _request = await run({"source": "all_agents"}, "text")
    assert {first_id, second_id, outside_id} <= offered
    assert called == set()


async def test_a_scope_with_no_listed_agent_runs_the_model_with_no_tools(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    response = await rig.owner.post(
        f"{rig.api_url}/agent/deleteAgent", json={"agent_id": agent_id}
    )
    assert response.status_code == 200, response.text
    tag = marker("text")

    request_id, _ack = await _send(rig, room_id, f"gone {tag}")
    done = await finished(rig, room_id, request_id, tag)

    # Plan 7.1: a non-empty scope whose agents give no tool still runs,
    # with only the host's request_user_input (B5 plan 4.11).
    assert done.turn["status"] == "completed"
    (request,) = done.requests
    assert [tool["name"] for tool in request["tools"]] == ["request_user_input"]
    assert done.turn["tool_targets"] == []


async def _refused(rig, room_id: str, scope: dict, agent) -> dict:
    """The answer of a send whose scope is refused, which leaves nothing."""

    tag = marker("text")
    request_id = secrets.token_hex(8)
    rows = len(await rig.rows(room_id))
    ack = await rig.send(
        room_id, f"refused {tag}", client_request_id=request_id, scope=scope
    )
    assert ack["success"] is False, ack
    assert await rig.turns(room_id) == []
    assert await rig.messages(room_id) == []
    assert len(await rig.rows(room_id)) == rows
    assert rig.model_requests(tag) == []
    assert agent.received == []
    return ack


async def test_a_mention_of_an_unknown_agent_is_refused(rig):
    agent_id, agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])

    ack = await _refused(
        rig, room_id, {"source": "mention", "agent_ids": ["no-such-agent"]}, agent
    )

    assert ack["status_code"] == 400
    assert ack["scope_resolution_error"]["code"] == "unauthorized_candidate_scope"


async def test_a_deleted_group_is_refused(rig):
    agent_id, agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    created = await rig.owner.post(
        f"{rig.api_url}/agentGroups", json={"name": "Gone", "agents": [agent_id]}
    )
    assert created.status_code == 200, created.text
    group = created.json()
    group_id = group.get("group_id") or group["group"]["group_id"]
    deleted = await rig.owner.delete(f"{rig.api_url}/agentGroups/{group_id}")
    assert deleted.status_code == 200, deleted.text

    ack = await _refused(
        rig, room_id, {"source": "saved_group", "group_id": group_id}, agent
    )

    assert ack["status_code"] == 404
    assert ack["scope_resolution_error"]["code"] == "group_not_usable"


async def test_an_agent_switched_off_is_not_offered_and_its_mention_is_refused(rig):
    off_id, off = await rig.add_agent(name="Off")
    on_id, _on = await rig.add_agent(name="On")
    room_id = await rig.create_room([off_id, on_id])
    # As the health check stores it; the reason keeps the check from undoing it.
    await rig.update(
        "agents",
        {"agent_id": off_id},
        {"$set": {"agent_status": "inactive", "inactive_reason": "rig"}},
    )

    ack = await _refused(
        rig, room_id, {"source": "mention", "agent_ids": [off_id]}, off
    )
    assert ack["status_code"] == 400
    assert ack["scope_resolution_error"]["code"] == "unauthorized_candidate_scope"

    tag = marker("text")
    listings = rig.proxy.seen("GET", "/api/v1/agents/discovery")
    request_id, _ack = await _send(rig, room_id, f"on {tag}")
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"
    assert [t["agent_id"] for t in done.turn["tool_targets"]] == [on_id]
    # One listing per send.
    assert rig.proxy.seen("GET", "/api/v1/agents/discovery") == listings + 1


async def _create(rig, **seed) -> dict:
    response = await rig.owner.post(
        f"{rig.api_url}/rooms",
        json={"room_name": "Seeded", "room_owner_name": "Rig Owner", **seed},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_new_room_takes_its_members_from_the_listing(rig):
    on_id, _on = await rig.add_agent(name="Member")
    off_id, _off = await rig.add_agent(name="Off")
    created = await rig.owner.post(
        f"{rig.api_url}/agentGroups", json={"name": "Seed", "agents": [off_id, on_id]}
    )
    group = created.json()
    group_id = group.get("group_id") or group["group"]["group_id"]
    await rig.update(
        "agents",
        {"agent_id": off_id},
        {"$set": {"agent_status": "inactive", "inactive_reason": "rig"}},
    )

    from_group = await _create(
        rig, membership_seed_input="saved_group", seed_group_id=group_id
    )
    from_all = await _create(rig, membership_seed_input="all_current_agents")
    manual = await _create(rig, membership_seed_input="manual", room_agent_ids=[on_id])
    refused = await _create(
        rig, membership_seed_input="manual", room_agent_ids=[on_id, off_id]
    )
    no_group = await _create(
        rig, membership_seed_input="saved_group", seed_group_id="no-such-group"
    )

    assert from_group["room"]["room_agent_set"] == {on_id: "Member"}
    assert from_group["room"]["source_group_name"] == "Seed"
    assert from_all["room"]["room_agent_set"][on_id] == "Member"
    assert off_id not in from_all["room"]["room_agent_set"]
    assert manual["room"]["room_agent_set"] == {on_id: "Member"}
    assert (refused["success"], refused["status_code"], refused["error"]) == (
        False,
        400,
        f"These agents are not available: {off_id}",
    )
    assert (no_group["success"], no_group["status_code"]) == (False, 404)


# -- history and quotes ----------------------------------------------------------------


async def test_the_next_turn_sees_the_earlier_one(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    first_tag = marker("text")
    first_id, _ack = await _send(rig, room_id, f"one {first_tag}")
    await finished(rig, room_id, first_id, first_tag)

    second_tag = marker("text")
    second_id, _ack = await _send(rig, room_id, f"two {second_tag}")
    done = await finished(rig, room_id, second_id, second_tag)

    (request,) = done.requests
    roles = [(m["role"], m["parts"][0].get("text")) for m in request["messages"]]
    assert roles == [
        ("user", f"one {first_tag}"),
        ("assistant", "Hello, world."),
        ("user", f"two {second_tag}"),
    ]


async def test_a_long_room_keeps_the_last_ten_messages(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    for turn in range(21):
        tag = marker("text")
        request_id, _ack = await _send(rig, room_id, f"turn {turn} {tag}")
        await finished(rig, room_id, request_id, tag)

    tag = marker("text")
    request_id, _ack = await _send(rig, room_id, f"last {tag}")
    done = await finished(rig, room_id, request_id, tag)

    (request,) = done.requests
    history = request["messages"][:-1]
    assert len(history) == 10
    assert history[0]["parts"][0]["text"].startswith("turn 16 ")
    assert history[-1]["parts"][0]["text"] == "Hello, world."


async def test_quotes_of_an_agent_card_and_a_message_are_accepted(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, ack = await _send(rig, room_id, f"quote {tag}")
    done = await finished(rig, room_id, request_id, tag)
    (call,) = done.turn["calls"]

    card = f"orchestrator:{done.turn['turn_id']}:{call['call_id']}"
    for source_id, kind in [(card, "agent"), (ack["message_id"], "user_turn")]:
        tag = marker("text")
        quote = {"text": "quoted", "source_message_id": source_id, "source_kind": kind}
        request_id, _ack = await _send(
            rig, room_id, f"about {tag}", extra={"quote": quote}
        )
        quoted = await finished(rig, room_id, request_id, tag)
        assert quoted.turn["status"] == "completed"

    bad = await rig.send(
        room_id,
        f"bad {marker('text')}",
        extra={
            "quote": {
                "text": "quoted",
                "source_message_id": f"orchestrator:{done.turn['turn_id']}:inv_none",
                "source_kind": "agent",
            }
        },
    )
    assert bad["success"] is False


# -- an acknowledging agent ----------------------------------------------------------


async def test_an_acknowledged_step_holds_its_slot_with_the_clock_stopped(rig):
    gate = asyncio.Event()
    agent_id, agent = await rig.add_agent(acknowledge=True, gate=gate, reply="late")
    room_id = await rig.create_room([agent_id])
    tag = marker("one_call")
    request_id, _ack = await _send(rig, room_id, f"slow {tag}")

    async def working():
        turn = await rig.turn(room_id, request_id)
        if not turn or not turn.get("calls"):
            return None
        step = await _step(rig, turn["session_id"], turn["calls"][0]["step_id"])
        return (turn, step) if step and step["state"] == "working" else None

    turn, _step_read = await _until(working)
    await asyncio.sleep(1.0)
    turn = await rig.turn(room_id, request_id)
    # The turn waits on the open Step with its clock stopped (section 10).
    assert turn["status"] == "waiting"
    assert turn["calls"][0]["step_state"] == "working"
    assert turn["loop_state"]["budget"]["suspended_at"] is not None
    assert agent.received == [with_message("first task", f"slow {tag}")]

    gate.set()
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"
    (result,) = tool_results(done.requests[1])
    assert result["content"].endswith("\nlate")


# -- accept --------------------------------------------------------------------------


async def test_a_refused_store_leaves_no_turn_and_a_retry_is_evaluated_again(rig):
    room_id = await rig.create_room([])
    request_id = secrets.token_hex(8)
    tag = marker("text")

    refused = await rig.send(room_id, f"empty {tag}", client_request_id=request_id)
    assert refused["success"] is False
    assert await rig.turn(room_id, request_id) is None

    agent_id, _agent = await rig.add_agent()
    retried = await rig.send(
        room_id,
        f"again {tag}",
        client_request_id=request_id,
        scope={"source": "mention", "agent_ids": [agent_id]},
    )
    assert retried["success"] is True, retried
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"


async def test_two_concurrent_sends_with_one_id_make_one_turn(rig):
    agent_id, _agent = await rig.add_agent()
    room_id = await rig.create_room([agent_id])
    request_id = secrets.token_hex(8)
    tag = marker("text")
    message_id = secrets.token_hex(8)
    extra = {"message_id": message_id}

    first, second = await asyncio.gather(
        rig.send(room_id, f"twice {tag}", client_request_id=request_id, extra=extra),
        rig.send(room_id, f"twice {tag}", client_request_id=request_id, extra=extra),
    )

    assert first["success"] is True, first
    assert second["success"] is True, second
    assert first["message_id"] == second["message_id"]
    done = await finished(rig, room_id, request_id, tag)
    assert done.turn["status"] == "completed"
    assert len(await rig.turns(room_id)) == 1
    assert len(done.requests) == 1
