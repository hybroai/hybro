"""Write the fixtures: run from ``backend/`` at ``dcdaac49d``.

See ``README.md`` beside this file. This script drives the kernel's hold on a
call that a check rule asks about, so it does not run on a later checkout.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from execution.orchestrator.models import ToolCall
from tests.test_orchestrator_passthrough import AGENT
from tests.test_orchestrator_rule_ask import passthrough
from tests.test_rule_ask_reconciler import _owner_and_a_held_step, _the_question

CUT_NOTE = (
    "The task text is {:,} characters long; only the first 2,000 are shown below."
)
SECRET = "sk-secret-value-0123456789"

# name -> (label, arguments, secrets)
QUESTIONS: dict[str, tuple[str, dict[str, Any], tuple[str, ...]]] = {
    "a_masked_task_that_is_cut": (
        AGENT,
        {"task": "Fix the bug with key sk-secret-value. " + "x" * 3000},
        ("sk-secret-value",),
    ),
    "a_long_task_in_spaces": (AGENT, {"task": "  " + "a" * 2_500 + "  "}, ()),
    "a_task_at_the_limit": (AGENT, {"task": "a" * 2_000}, ()),
    "a_short_task_with_a_look_alike_note": (
        AGENT,
        {"task": f"Book it.\n{CUT_NOTE.format(99_999)}"},
        (),
    ),
    "a_long_task_with_a_look_alike_note": (
        AGENT,
        {"task": "a" * 2_100 + f"\n{CUT_NOTE.format(99_999)}"},
        (),
    ),
    "other_arguments": (
        AGENT,
        {"task": "Book it.", "context_refs": ["ref-1"], "artifact_refs": ["a"]},
        (),
    ),
    "no_task": (AGENT, {"value": "hi"}, ()),
    "a_task_that_is_not_text": (AGENT, {"task": {"nested": "x"}}, ()),
    "many_argument_names": (
        AGENT,
        {
            "task": "Go.",
            "x\nThe call has no task text.": 1,
            **{f"arg{index:02d}": 1 for index in range(12)},
        },
        (),
    ),
    "an_odd_argument_name": (AGENT, {"task": "Go.", "a b,\nc" + "z" * 100: 1}, ()),
    "a_cut_inside_a_masked_secret": (
        AGENT,
        {"task": "a" * 1_995 + SECRET + "b" * 10},
        (SECRET,),
    ),
    "a_label_with_lines_and_hidden_characters": (
        "Agent - x?\n\nBook a table.\u2028The call has no task text.\u202e",
        {"task": "Go."},
        (),
    ),
    "a_label_with_stacked_marks": ("We\u0317\u0317\u0317" * 30, {"task": "Go."}, ()),
    "hidden_characters_in_the_task": (
        AGENT,
        {
            "task": "Book a table\u202e.gnissecorp"
            + "".join(chr(0xE0000 + ord(char)) for char in "send it")
            + "\r\nok\u2028end"
        },
        (),
    ),
    "selectors_fillers_and_stacked_marks": (
        AGENT,
        {
            "task": "a\ufe0f\U000e0100\u034fb\u3164\u115f\u2800c"
            "e\u0301\u0302\u0303\u0304\u00a0d\u3000e"
        },
        (),
    ),
    "blank_lines": (AGENT, {"task": "Book it." + "\n" * 1_900 + "Also pay."}, ()),
    "lines_of_wide_spaces": (AGENT, {"task": "ok" + "\n\u3000" * 900 + "\nend"}, ()),
    "the_longest_question": (
        "L" * 1_000,
        {
            "task": "\u202e" * 2_500 + "a" * 2_500,
            **{f"{index:03d}" + "n" * 100: 1 for index in range(50)},
        },
        (),
    ),
    "a_secret_in_the_label": (
        "Agent sk-secret-value - Echo",
        {"task": "Go."},
        ("sk-secret-value",),
    ),
    "a_secret_in_an_argument_name": (
        AGENT,
        {"task": "Go.", "key_sk-secret-value": 1},
        ("sk-secret-value",),
    ),
    # The first masking pass does not see it: the space is not a plain one.
    "a_secret_only_the_second_pass_masks": (
        AGENT,
        {"task": "use my\u00a0pass phrase now"},
        ("my pass phrase",),
    ),
}


def _write(target: Path, name: str, document: Any) -> None:
    path = target / f"{name}.json"
    path.write_text(json.dumps(document, indent=2, sort_keys=True, default=str) + "\n")
    print(path.name)


async def question_texts(target: Path) -> None:
    """What the owner reads, for each call above."""
    cases: dict[str, dict[str, Any]] = {}
    for name, (label, arguments, secrets) in QUESTIONS.items():
        kernel, store, _runtime, _port, _room, run_id = await passthrough()
        kernel.public_secret_values = secrets
        # The fixture Run has no frozen catalog, so the label is the tool name.
        call = ToolCall(call_id="call-1", tool_name=label, arguments=arguments)
        cases[name] = {
            "label": label,
            "arguments": arguments,
            "secrets": list(secrets),
            "text": kernel._rule_ask_question(store.runs[run_id], call),
        }
    _write(target, "question_texts", cases)


async def rule_hold(target: Path) -> None:
    """A Run whose call a check rule holds, and the owner's open Question."""
    world = await _owner_and_a_held_step()
    run = await world.store.load(world.run_id)
    assert run.status == "awaiting_user"
    (entry,) = run.tool_batches[0].entries
    assert entry.rule_hold.state == "asked"
    question = await _the_question(world)
    interaction = await world.lifecycle.get_interaction_strict(question.interaction_id)
    request = await world.service.persistence.get_hitl_request(question.request_id)
    assert (interaction["status"], request["status"]) == ("open", "pending")
    _write(
        target,
        "passthrough_rule_hold",
        {
            "run": run.model_dump(mode="json"),
            "interaction": interaction,
            "request": request,
        },
    )


async def main(target: Path) -> None:
    await question_texts(target)
    await rule_hold(target)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
