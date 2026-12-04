"""The card rules a step's catalog and agent discovery share."""

import pytest

from common.utils.agent_card_skills import AgentCardSkills, CardSkill, agent_card_skills


def _read(raw_card, *, name=None, description=None) -> AgentCardSkills:
    return agent_card_skills(
        raw_card,
        agent_id="agent-1",
        registry_name=name,
        registry_description=description,
    )


def _skill_ids(skills) -> list[str]:
    return [skill.skill_id for skill in _read({"skills": skills}).skills]


def test_a_skill_is_named_by_its_id():
    assert _skill_ids([{"id": "flights", "name": "Flights"}]) == ["flights"]


@pytest.mark.parametrize("skill_id", [None, "", "   ", 42, True, ["x"], {"a": 1}])
def test_a_missing_blank_or_non_string_id_falls_back_to_the_name(skill_id):
    skill = {"name": "Cars"} if skill_id is None else {"id": skill_id, "name": "Cars"}
    assert _skill_ids([skill]) == ["Cars"]


@pytest.mark.parametrize("name", [None, "", "  ", 7, False, ["x"]])
def test_a_skill_with_neither_id_nor_name_is_dropped(name):
    skill = {} if name is None else {"id": "", "name": name}
    assert _read({"skills": [skill]}).skills == ()


def test_a_repeated_identity_keeps_the_first_in_card_order():
    skills = _read(
        {
            "skills": [
                {"id": "b", "name": "First b"},
                {"id": "a"},
                {"id": "b", "name": "Second b"},
                {"id": "  ", "name": "a"},
            ]
        }
    ).skills
    assert skills == (
        CardSkill(skill_id="b", name="First b", description=""),
        CardSkill(skill_id="a", name="a", description=""),
    )


def test_a_non_blank_id_is_kept_as_written():
    assert _skill_ids([{"id": " trains "}]) == [" trains "]


def test_non_object_skills_and_a_non_list_skills_value_are_ignored():
    assert _skill_ids(["text", 42, None, {"id": "ok"}]) == ["ok"]
    assert _read({"skills": "legacy"}).skills == ()
    assert _read({}).skills == ()


def test_skill_name_and_description_fallbacks():
    read = _read(
        {
            "description": "Agent text",
            "skills": [
                {"id": "named", "name": "Named", "description": "Own text"},
                {"id": "blank-name", "name": "  "},
                {"id": "numeric", "description": 7},
            ],
        }
    )
    assert read.skills == (
        CardSkill(skill_id="named", name="Named", description="Own text"),
        CardSkill(skill_id="blank-name", name="blank-name", description="Agent text"),
        CardSkill(skill_id="numeric", name="numeric", description="7"),
    )
    assert _read({"skills": [{"id": "x"}]}).skills[0].description == ""


@pytest.mark.parametrize(
    ("card", "input_modes", "output_modes"),
    [
        ({}, ["text"], []),
        (
            {
                "defaultInputModes": ["a"],
                "default_input_modes": ["b"],
                "input_modes": ["c"],
                "defaultOutputModes": ["x"],
                "default_output_modes": ["y"],
                "output_modes": ["z"],
            },
            ["a"],
            ["x"],
        ),
        (
            {"default_input_modes": ["b"], "default_output_modes": ["y"]},
            ["b"],
            ["y"],
        ),
        (
            {"input_modes": ["text", "image/png"], "output_modes": ["z"]},
            ["text", "image/png"],
            ["z"],
        ),
        (
            {"defaultInputModes": "text", "input_modes": ["c"], "output_modes": "x"},
            ["c"],
            [],
        ),
        ({"defaultInputModes": [], "defaultOutputModes": []}, [], []),
        ({"defaultInputModes": ["text", 5, True]}, ["text", "5", "True"], []),
    ],
)
def test_modes_take_the_first_list_in_spelling_order(card, input_modes, output_modes):
    read = _read(card)
    assert read.input_modes == input_modes
    assert read.output_modes == output_modes


def test_name_and_description_fall_back_to_the_registry_then_the_agent_id():
    assert (_read({"name": "Card", "description": "Card text"}, name="R").name) == (
        "Card"
    )
    registry = _read({}, name="Registry", description="Registry text")
    assert (registry.name, registry.description) == ("Registry", "Registry text")
    bare = _read({})
    assert (bare.name, bare.description) == ("agent-1", "")


def test_card_name_and_description_are_kept_unstripped_and_uncut():
    read = _read({"name": "   ", "description": "D" * 600})
    assert read.name == "   "
    assert read.description == "D" * 600


def test_a_non_string_truthy_agent_name_and_description_are_stringified():
    read = _read({"name": 12, "description": ["x"]})
    assert (read.name, read.description) == ("12", "['x']")
