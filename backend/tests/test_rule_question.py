"""The question a check rule asks the owner: its text, its label, its id."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from execution.adapters.agent_candidates import AgentServiceCandidateSource
from execution.orchestrator.public_text import sanitize_public_text
from session.rule_question import call_label, rule_question_text, step_question_id
from tests._held_calls import QUESTION_TEXTS


@pytest.mark.parametrize("name", QUESTION_TEXTS)
def test_the_text_is_the_frozen_one(name):
    case = QUESTION_TEXTS[name]

    text = rule_question_text(
        case["label"],
        case["arguments"],
        sanitize=sanitize_public_text,
        secrets=tuple(case["secrets"]),
    )

    assert text == case["text"]


CARDS = {
    "two skills": {
        "name": "Travel Planner",
        "skills": [{"id": "plan", "name": "Plan a trip"}, {"id": "book"}],
    },
    "a skill with no name": {"name": "Coder", "skills": [{"id": "review"}]},
    "a long name": {"name": "N" * 110, "skills": [{"id": "s", "name": "A skill"}]},
    "no skills": {"name": "  Echo  "},
    "no name": {"skills": [{"id": "s", "name": "Do it"}]},
    "blank": {"name": "   "},
}


@pytest.mark.parametrize("name", CARDS)
async def test_the_label_is_the_one_the_run_gives_the_call(name):
    """The owner reads the same label on the question and on the Run."""
    info = SimpleNamespace(
        agent_id="agent-1",
        name="Registry name",
        description="",
        raw_card=CARDS[name],
        status="active",
        is_public=True,
        provider_id=None,
        url="http://agent",
        capabilities=[],
    )

    async def get_agents_by_ids(_ids):
        return [info]

    source = AgentServiceCandidateSource(
        agents=SimpleNamespace(get_agents_by_ids=get_agents_by_ids)
    )
    candidates = await source.list_candidates(
        run_id="run-1",
        conversation_id="conv-1",
        room_epoch=1,
        requesting_subject_id="owner-1",
        candidate_agent_ids=["agent-1"],
    )

    def label(skill_id):
        return call_label(
            CARDS[name],
            agent_id="agent-1",
            registry_name="Registry name",
            skill_id=skill_id,
        )

    assert label(None) == candidates[0].display_name
    assert [label(c.skill_id) for c in candidates] == [
        c.display_name for c in candidates
    ]


def test_a_skill_the_card_does_not_list_is_named_by_its_id():
    assert (
        call_label(
            CARDS["two skills"],
            agent_id="agent-1",
            registry_name=None,
            skill_id="sell",
        )
        == "Travel Planner - sell"
    )


def test_the_question_of_a_step_keeps_its_id():
    assert step_question_id("msg-1") == step_question_id("msg-1")
    assert step_question_id("msg-1") != step_question_id("msg-2")
