"""How Hybro reads what an agent asks: the first rule that fits."""

from __future__ import annotations

import json
from typing import Any

import pytest

from a2a_adapter.webhook_payloads import parse_stream_frame
from common.a2a_constants import HYBRO_A2A_INTERACTION_METADATA_KEY
from common.dto.question import AgentQuestion
from execution.question import MAX_QUESTION_CHARS, SIGN_IN_TEXT, read_question
from tests.fakes.a2a_v1_agent import input_required_task_payload

SECRET = "hunter2-configured"
DAY = {
    "question_id": "day",
    "interaction_kind": "questionnaire",
    "prompt": "Which day?",
    "answer_kind": "single_choice",
    "choices": [{"value": "fri", "label": "Friday"}, {"value": "sat"}],
}
DELETE = {
    "question_id": "delete",
    "interaction_kind": "policy_decision",
    "prompt": "Delete the branch?",
    "answer_kind": "policy_decision",
}
LOGIN = {
    "question_id": "login",
    "interaction_kind": "auth_challenge",
    "prompt": "Open the link",
    "answer_kind": "authorization_result",
}


def _spec(*questions: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "interaction_id": "i-1",
        "questions": list(questions),
        **changes,
    }


def _read(
    text: str = "",
    raw: Any = None,
    *,
    state: str = "input-required",
    secrets: tuple[str, ...] = (SECRET,),
) -> AgentQuestion | None:
    """As ``execution`` reads it: from the parsed frame of the agent's stream."""
    metadata = None if raw is None else {HYBRO_A2A_INTERACTION_METADATA_KEY: raw}
    task = input_required_task_payload(question=text, metadata=metadata)
    frame = {"jsonrpc": "2.0", "id": 1, "result": {"task": task}}
    _kind, parsed = parse_stream_frame(frame, "m-1")
    return read_question(parsed, state, secret_values=secrets)


def test_plain_text_is_a_question_without_items():
    assert _read("Which city?") == AgentQuestion(kind="information", text="Which city?")


def test_a_questionnaire_keeps_its_questions():
    questions = [
        DAY | {"header": "Day", "allow_other": True},
        {
            "question_id": "extras",
            "interaction_kind": "questionnaire",
            "prompt": "Any extras?",
            "answer_kind": "multi_choice",
            "choices": [
                {"value": "wifi", "label": "Wifi", "description": "On board"},
                {"value": "meal"},
            ],
            "required": False,
        },
        {
            "question_id": "note",
            "interaction_kind": "questionnaire",
            "prompt": "A note?",
            "answer_kind": "text",
        },
        {
            "question_id": "sure",
            "interaction_kind": "questionnaire",
            "prompt": "Sure?",
            "answer_kind": "confirmation",
        },
    ]
    question = _read("Plan it", _spec(*questions))
    assert (question.kind, question.text) == ("information", "Plan it")
    assert question.interaction_id == "i-1" and question.decision_ids == ()
    day, extras, note, sure = question.items
    assert (day.header, day.choices, day.allow_other) == ("Day", ["fri", "sat"], True)
    assert [option.label for option in day.choice_options] == ["Friday", None]
    assert extras.choice_options[0].description == "On board"
    assert extras.required is False
    assert (note.answer_kind, sure.answer_kind) == ("text", "confirmation")


def test_a_questionnaire_needs_no_message_text():
    question = _read("", _spec(DAY))
    assert question.text == "" and len(question.items) == 1


def test_an_approval_keeps_the_ids_of_its_items():
    second = DELETE | {"question_id": "push", "prompt": "Push it?"}
    question = _read("Delete the branch? Please.", _spec(DELETE, second))
    assert question == AgentQuestion(
        kind="permission",
        # The prompt the text already has is not repeated.
        text="Delete the branch? Please.\n\nPush it?",
        interaction_id="i-1",
        decision_ids=("delete", "push"),
    )


def test_an_approval_beside_a_question_is_one_untyped_approval():
    question = _read("Go on?", _spec(DELETE, DAY))
    assert question == AgentQuestion(
        kind="permission",
        text="Go on?\n\nDelete the branch?\n\nWhich day?\nFriday\nsat",
    )


@pytest.mark.parametrize("beside", [(), (DAY,), (DELETE,), (DAY, DELETE)])
def test_an_auth_challenge_is_a_sign_in_whatever_is_beside_it(beside):
    question = _read("Sign in at https://a.test", _spec(*beside, LOGIN))
    assert question == AgentQuestion(kind="sign_in", text="Sign in at https://a.test")


@pytest.mark.parametrize(
    ("text", "raw", "shown"),
    [
        ("Log in first", None, "Log in first"),
        ("", None, SIGN_IN_TEXT),
        ("", _spec(DAY), "Which day?\nFriday\nsat"),
        ("Log in first", _spec(DAY), "Log in first"),
    ],
)
def test_auth_required_is_a_sign_in(text, raw, shown):
    question = _read(text, raw, state="auth-required")
    assert question == AgentQuestion(kind="sign_in", text=shown)


BROKEN = [
    lambda item: _spec(item, schema_version=2),
    lambda item: _spec(item, surprise=True),
    lambda item: _spec(item, item),
    lambda item: _spec(item | {"surprise": True}),
    lambda item: {"questions": {"first": item}},
    lambda item: [item],
]


@pytest.mark.parametrize("broken", BROKEN)
def test_metadata_that_is_not_valid_keeps_a_sign_in_and_an_approval(broken):
    assert _read("Hello", broken(DAY)) == AgentQuestion(
        kind="information", text="Hello"
    )
    assert _read("", broken(DAY)) is None
    assert _read("Hello", broken(LOGIN)) == AgentQuestion(kind="sign_in", text="Hello")
    assert _read("", broken(LOGIN)).text.startswith("Open the link")
    approval = _read("Delete the branch?", broken(DELETE))
    assert approval == AgentQuestion(kind="permission", text="Delete the branch?")


UNNAMED = {key: value for key, value in LOGIN.items() if key != "interaction_kind"}


@pytest.mark.parametrize(
    "item",
    [
        UNNAMED,
        UNNAMED | {"interaction_kind": "questionnaire"},
        LOGIN | {"interaction_kind": "AUTH_CHALLENGE"},
        LOGIN | {"interaction_kind": " auth-challenge "},
        LOGIN | {"interaction_kind": "authChallenge", "answer_kind": "text"},
        LOGIN | {"interaction_kind": "auth challenge", "answer_kind": "text"},
        UNNAMED | {"answer_kind": "authorizationResult"},
        LOGIN | {"answer_kind": "text"},
        LOGIN | {"interaction_kind": "Kind.AUTH_CHALLENGE", "answer_kind": "text"},
        LOGIN | {"interaction_kind": "auth\u2011challenge", "answer_kind": "text"},
        LOGIN | {"interaction_kind": "auth\nchallenge", "answer_kind": "text"},
        LOGIN | {"interaction_kind": "authentication_challenge", "answer_kind": "text"},
        UNNAMED | {"answer_kind": "authorization\\result"},
        {"interaction_kind": "Auth-Challenge", "prompt": LOGIN["prompt"]},
    ],
)
def test_a_sign_in_that_is_badly_named_is_a_sign_in(item):
    """Its answer may be a password, so it must not be stored as one to a question."""
    assert _read("Hello", _spec(item)) == AgentQuestion(kind="sign_in", text="Hello")
    assert _read("", _spec(DAY, item)).text.endswith("Open the link")
    once = json.dumps(_spec(item))
    for raw in (once, json.dumps(once), _spec() | {"questions": json.dumps([item])}):
        assert _read("Hello", raw) == AgentQuestion(kind="sign_in", text="Hello")


def test_a_valid_question_about_a_sign_in_is_a_question():
    """Only metadata that is not valid is searched for a sign-in's name."""
    merge = DELETE | {"prompt": "Merge the auth_challenge branch?"}
    assert _read("", _spec(merge)).kind == "permission"
    assert _read("", _spec(merge, schema_version=2)).kind == "sign_in"


def test_deep_metadata_text_is_left_out():
    raw = "[" * 1500 + "]" * 1500
    assert _read("Hello", raw) == AgentQuestion(kind="information", text="Hello")


@pytest.mark.parametrize("raw", ["text", 3, [], {}, {"questions": None}])
def test_metadata_that_is_no_question_is_left_out(raw):
    assert _read("Which city?", raw).kind == "information"


def test_an_answered_question_in_the_history_is_not_read():
    """After an answer the agent's old message, with its metadata, is history."""
    task = input_required_task_payload(question="Which day?")
    old = task["status"].pop("message")
    old["metadata"] = {HYBRO_A2A_INTERACTION_METADATA_KEY: _spec(DAY)}
    task["history"] = [old]
    _kind, parsed = parse_stream_frame({"task": task}, "m-1")
    assert len(parsed.history) == 1
    assert read_question(parsed, "input-required", secret_values=()) is None


def test_a_question_with_nothing_to_show_is_unusable():
    assert _read("") is None
    assert _read("  \n") is None
    assert _read("", _spec(DELETE | {"prompt": " "})) is None


def test_the_size_of_a_question_is_limited():
    assert _read("x" * MAX_QUESTION_CHARS) is not None
    assert _read("x" * (MAX_QUESTION_CHARS + 1)) is None
    assert _read("x" * MAX_QUESTION_CHARS, _spec(DAY)) is None
    assert _read("x" * (MAX_QUESTION_CHARS + 1), state="auth-required") is None


def test_the_link_of_a_sign_in_stays_whole():
    link = "https://a.test/login?token=abc123&state=9"
    assert _read(f"Open {link}", state="auth-required").text == f"Open {link}"
    with_secret = _read(f"Open {link} {SECRET}", _spec(LOGIN)).text
    assert with_secret == f"Open {link} [REDACTED]"
    # Any other question is redacted as a reply is.
    assert "abc123" not in _read(f"Open {link}").text


def test_a_secret_in_a_text_or_a_label_is_redacted():
    item = DAY | {
        "prompt": f"Use {SECRET}?",
        "choices": [{"value": "fri", "label": SECRET}, {"value": "sat"}],
    }
    question = _read(f"My {SECRET}", _spec(item))
    assert question.text == "My [REDACTED]"
    (shown,) = question.items
    assert shown.prompt == "Use [REDACTED]?"
    assert shown.choice_options[0].label == "[REDACTED]"
    assert shown.choices == ["fri", "sat"]
    approval = _read("", _spec(DELETE | {"prompt": f"Print {SECRET}?"}))
    assert approval.text == "Print [REDACTED]?"
    assert approval.decision_ids == ("delete",)


@pytest.mark.parametrize(
    "item",
    [
        DAY | {"choices": [{"value": SECRET, "label": "Friday"}, {"value": "sat"}]},
        DAY | {"question_id": SECRET},
        # The redaction makes the label longer than a label may be.
        DAY | {"choices": [{"value": "fri", "label": "ab" * 100}, {"value": "sat"}]},
    ],
)
def test_a_question_that_redaction_would_break_is_plain_text(item):
    secrets = (SECRET, "ab")
    question = _read("Plan it", _spec(item), secrets=secrets)
    assert question.kind == "information"
    assert question.items == () and question.interaction_id is None
    assert question.text.startswith("Plan it\n\nWhich day?\n")
    assert SECRET not in question.text
