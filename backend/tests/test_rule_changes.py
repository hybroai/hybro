"""What the console's Rules page shows and sends, against the real decision.

``frontend/tests/fixtures/rule-changes.json`` is written by the frontend test
``rules.test.ts``: what the page shows for a stored list, and the requests of
each change. Here the real ``evaluate``, ``PolicyService`` and
``MongoRuleRepository`` take the same lists and requests.

A rule is written ``id:agent:answer:on``, with ``*`` for any agent.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from itertools import count, pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from policy import PolicyService
from policy.evaluate import evaluate
from policy.models import CheckRule, RuleCreate, RuleReplace
from policy.repository import MongoRuleRepository
from tests.fakes.policy import MemoryRuleStore
from tests.test_policy_repository import _OrderCollection

NOW = datetime(2026, 12, 26, tzinfo=UTC)
FILE = Path(__file__).parents[2] / "frontend/tests/fixtures/rule-changes.json"
CASES = json.loads(FILE.read_text())
CHANGES: list[dict[str, Any]] = CASES["changes"]
# g is an agent that was removed; z never has a rule.
AGENTS = "abgz"


def _rules(text: str) -> list[CheckRule]:
    rules = []
    for position, item in enumerate(text.split()):
        rule_id, agent, answer, on = item.split(":")
        rules.append(
            CheckRule(
                rule_id=rule_id,
                agent_id=None if agent == "*" else agent,
                answer=answer,
                enabled=on == "on",
                position=position,
                created_at=NOW + timedelta(seconds=position),
                updated_at=NOW,
            )
        )
    return rules


def _written(rules: list[CheckRule], names: dict[str, str]) -> str:
    return " ".join(
        f"{names.get(r.rule_id, r.rule_id)}:{r.agent_id or '*'}:{r.answer}:"
        f"{'on' if r.enabled else 'off'}"
        for r in rules
    )


def _answers(rules: list[CheckRule], agents: str = AGENTS) -> list[str]:
    return [evaluate(rules, agent).answer for agent in agents]


def _name(case: dict[str, Any]) -> str:
    return f"{case['rules']} {json.dumps(case['change'])}"


def test_the_page_shows_what_applies_for_every_list():
    assert len(CASES["lists"]) > 500
    for shown in CASES["lists"]:
        rules = _rules(shown["rules"])
        assert _answers(rules, "abz") == shown["answers"].split(), shown

        lines = [line.split(":") for line in shown["lines"].split()]
        ids = [rule_id for _, rule_id in lines if rule_id != "-"]
        assert sorted(ids) == [rule.rule_id for rule in rules], shown
        kinds = {rule_id: kind for kind, rule_id in lines}

        # z has no rule of its own, so it stands for every other agent.
        deciding = {evaluate(rules, rule.agent_id or "z").rule_id for rule in rules} | {
            evaluate(rules, "z").rule_id
        }
        for rule in rules:
            marked = kinds[rule.rule_id] == "never"
            assert marked == (rule.enabled and rule.rule_id not in deciding), shown
            if kinds[rule.rule_id] == "spare":
                assert not rule.enabled, shown
        clean = [rule for rule in rules if kinds[rule.rule_id] != "never"]
        assert _answers(clean) == _answers(rules), shown


async def _send(service: PolicyService, request: str, ids: dict[str, str]) -> str:
    """Do one request of the file; ``ids`` maps its new ids to the real ones.

    Returns the id of the rule it made, or nothing.
    """
    method, *words = request.split()
    if method == "ORDER":
        await service.reorder([ids.get(word, word) for word in words])
        return ""
    if method == "DELETE":
        await service.delete(ids.get(words[0], words[0]))
        return ""
    agent, answer, on = words[-1].split(":")
    fields = {
        "agent_id": None if agent == "*" else agent,
        "answer": answer,
        "enabled": on == "on",
    }
    if method == "POST":
        return (await service.create(RuleCreate(**fields))).rule_id
    assert method == "PUT"
    await service.update(ids.get(words[0], words[0]), RuleReplace(**fields))
    return ""


@pytest.mark.parametrize("case", CHANGES, ids=_name)
async def test_each_request_stores_what_the_page_expects(case: dict[str, Any]):
    store = MemoryRuleStore()
    for rule in _rules(case["rules"]):
        await store.insert(rule)
    clock = count(100)
    service = PolicyService(store, now=lambda: NOW + timedelta(seconds=next(clock)))
    ids: dict[str, str] = {}
    assert case["steps"]
    for number, step in enumerate(case["steps"], start=1):
        if made := await _send(service, step["request"], ids):
            ids[f"new_{number}"] = made
        stored = await store.list_all()
        assert _written(stored, {v: k for k, v in ids.items()}) == step["rules"]
        assert _answers(stored) == step["answers"].split()


@pytest.mark.parametrize("case", CHANGES, ids=_name)
def test_the_asked_answer_applies_and_nothing_else_changes(case: dict[str, Any]):
    change = case["change"]
    states = [_rules(case["rules"]), *(_rules(s["rules"]) for s in case["steps"])]
    before, after = _answers(states[0]), _answers(states[-1])
    assert case["answers"].split() == before
    decided = {rule.agent_id for rule in states[0] if rule.enabled}
    every_other = [agent for agent in AGENTS if agent not in decided]
    kind = change["kind"]
    asked: dict[str, str] = {}
    if kind == "rest":
        asked = dict.fromkeys(every_other, change["answer"])
    elif kind == "add" or (kind == "set" and change["enabled"]):
        asked = {change["agentId"]: change["answer"]}
    elif change.get("agentId") and not any(
        rule.enabled
        and rule.agent_id == change["agentId"]
        and rule.rule_id != change["rule"]
        for rule in states[0]
    ):
        # Off or deleted: it is one of the other agents now.
        asked = {change["agentId"]: evaluate(states[-1], "z").answer}
    if kind == "set":
        (stored,) = [r for r in states[-1] if r.rule_id == change["rule"]]
        assert (stored.answer, stored.enabled) == (change["answer"], change["enabled"])

    expected = dict(zip(AGENTS, before, strict=True)) | asked
    assert dict(zip(AGENTS, after, strict=True)) == expected
    for state in states:
        for agent, old, now in zip(AGENTS, before, _answers(state), strict=True):
            assert now in (old, asked.get(agent, old)), (agent, state)
    for step, (rules, moved) in zip(case["steps"], pairwise(states), strict=True):
        if step["request"].startswith("ORDER"):
            assert _answers(moved) == _answers(rules)


ORDERS = [
    (states, step["request"].split()[1:])
    for case in CHANGES
    for states, step in zip(
        [case["rules"], *(s["rules"] for s in case["steps"])],
        case["steps"],
        strict=False,
    )
    if step["request"].startswith("ORDER")
]


async def test_an_order_changes_no_answer_between_its_single_writes():
    assert ORDERS
    for text, order in ORDERS:
        rules = _rules(text)
        # Each rule has its own place, or all were created in one instant.
        for places in (range(len(rules)), [0] * len(rules)):
            records = [
                rule.model_copy(update={"position": place})
                for rule, place in zip(rules, places, strict=True)
            ]
            collection = _OrderCollection(records)
            seen: list[list[str]] = []

            def after_write(c=collection, seen=seen) -> None:
                stored = [CheckRule.model_validate(doc) for doc in c.in_order()]
                seen.append(_answers(stored))

            collection.after_write = after_write
            mongo = SimpleNamespace(collection=lambda _, c=collection: c)
            await MongoRuleRepository(mongo).set_positions(order, NOW)
            assert seen == [_answers(rules)] * len(rules), (text, order)
