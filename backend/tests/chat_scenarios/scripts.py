"""The scripted model's scripts, by name (``[scenario:<name>:<n>]``).

Each is a function of the model-turn index and the request's tool names.
A request with no tools (the wrap-up turn) always gets text.
"""

from __future__ import annotations

from chat.orchestrator.contracts.transcript import _HISTORICAL_TASK_LABEL
from tests.chat_scenarios.scripted_model import (
    ARTIFACTS,
    ATTACHMENTS,
    Call,
    Script,
    Step,
)


def _text(index: int, tools: list[str]) -> Step:
    return Step(deltas=("Hello", ", ", "world."))


def _one_call(index: int, tools: list[str]) -> Step:
    if index == 0 and tools:
        return Step(calls=(Call(0, {"task": "first task"}),))
    return Step(deltas=("All done.",))


def _call_each(index: int, tools: list[str]) -> Step:
    """One call to each agent tool in one batch, then the answer."""

    agents = [
        position
        for position, name in enumerate(tools)
        if name not in ("request_user_input", "surface_agent_questions")
    ]
    if index == 0 and agents:
        return Step(
            calls=tuple(
                Call(position, {"task": f"task {position}"}) for position in agents
            )
        )
    return Step(deltas=("Batch done.",))


def _two_batches(index: int, tools: list[str]) -> Step:
    """A call to the first tool in each of two model turns, then the answer."""

    if index < 2 and tools:
        return Step(calls=(Call(0, {"task": f"batch {index}"}),))
    return Step(deltas=("Both batches done.",))


def _unknown_tool(index: int, tools: list[str]) -> Step:
    """An unknown tool before a real one, then the answer."""

    if index == 0 and tools:
        return Step(
            calls=(
                Call("no_such_tool", {"task": "lost"}),
                Call(0, {"task": "never sent"}),
            )
        )
    return Step(deltas=("Recovered.",))


def _budget(index: int, tools: list[str]) -> Step:
    """Eleven calls, then one call a turn until the tools are taken away."""

    if not tools:
        return Step(deltas=("Wrapped up.",))
    count = 11 if index == 0 else 1
    return Step(
        calls=tuple(
            Call(0, {"task": f"call {index}-{position}"}) for position in range(count)
        )
    )


def _five_calls(index: int, tools: list[str]) -> Step:
    """Five calls to the first tool in one batch, then the answer."""

    if index == 0 and tools:
        return Step(calls=tuple(Call(0, {"task": f"task {n}"}) for n in range(5)))
    return Step(deltas=("Five done.",))


def _two_calls(index: int, tools: list[str]) -> Step:
    """Two calls to the first tool in one batch, then the answer."""

    if index == 0 and tools:
        return Step(calls=tuple(Call(0, {"task": f"task {n}"}) for n in range(2)))
    return Step(deltas=("Two done.",))


def _held_text(index: int, tools: list[str]) -> Step:
    """Text, held after its first delta until the test releases it."""

    return Step(deltas=("Held", " then done."), hold=True)


def _held_call(index: int, tools: list[str]) -> Step:
    """One call, then text held after its first delta until released."""

    if index == 0 and tools:
        return Step(calls=(Call(0, {"task": "first task"}),))
    return Step(deltas=("Held", " answer."), hold=True)


def _retry(index: int, tools: list[str]) -> Step:
    return Step(deltas=("After a retry.",), fail="retry_once")


def _retry_always(index: int, tools: list[str]) -> Step:
    return Step(fail="retry_always")


def _no_provider(index: int, tools: list[str]) -> Step:
    return Step(fail="provider_not_configured")


def _calls(*steps: tuple[Call, ...], answer: str = "Files done.") -> Script:
    """One batch per model turn while there are tools, then the answer."""

    def script(index: int, tools: list[str]) -> Step:
        if index < len(steps) and tools:
            return Step(calls=steps[index])
        return Step(deltas=(answer,))

    return script


def _task(task: str, **refs: object) -> Call:
    return Call(0, {"task": task, **refs})


# B6: files (tests/chat_scenarios/test_turn_files.py).
_FILES = {
    "files_in": _calls((_task("summarize", attachment_refs=ATTACHMENTS),)),
    "files_out": _calls(
        (_task("make it"),), (_task("use it", artifact_refs=ARTIFACTS),)
    ),
    "earlier_files": _calls(
        (_task("again", attachment_refs=[ATTACHMENTS[0]], artifact_refs=ARTIFACTS),)
    ),
    "first_attachment": _calls((_task("one", attachment_refs=[ATTACHMENTS[0]]),)),
    "all_attachments": _calls((_task("all", attachment_refs=ATTACHMENTS),)),
    "ten_files": _calls(
        (_task("make it"),),
        (_task("eleven", attachment_refs=ATTACHMENTS, artifact_refs=ARTIFACTS),),
        (_task("ten", attachment_refs=ATTACHMENTS),),
    ),
    "long_task": _calls((_task("t" * 10_000),)),
    "long_task_9000": _calls((_task("t" * 9_000),)),
    "two_file_calls": _calls(
        (
            _task("attachment", attachment_refs=[ATTACHMENTS[0]]),
            _task("returned", artifact_refs=ARTIFACTS),
        )
    ),
    "copy_then_more": _calls(
        (_task("first", attachment_refs=ATTACHMENTS),), (_task("second"),)
    ),
}
SURFACE = "surface_agent_questions"
ASK = "request_user_input"


def _surface(index: int, tools: list[str]) -> Step:
    """A call; then its question shown to the person; then the answer.
    A follow-up question after the card's answer is dropped by the answer."""

    if index == 0 and tools:
        return Step(calls=(Call(0, {"task": "first task"}),))
    if index == 1 and SURFACE in tools:
        return Step(calls=(Call(SURFACE, {}),))
    return Step(deltas=("Answered.",))


def _surface_then_reply(index: int, tools: list[str]) -> Step:
    """A call; its question shown to the person; after the card's answer, a
    reply to the follow-up question; the next question shown again; then
    text."""

    if index == 0 and tools:
        return Step(calls=(Call(0, {"task": "first task"}),))
    if index in (1, 3) and SURFACE in tools:
        return Step(calls=(Call(SURFACE, {}),))
    if index == 2 and tools:
        return Step(calls=(Call(0, {"task": "reply 2"}),))
    return Step(deltas=("Gave up.",))


def _reply(index: int, tools: list[str]) -> Step:
    """A call; then a reply to its question each turn (five), each with the
    label a model may copy from its history; then text."""

    if index == 0 and tools:
        return Step(calls=(Call(0, {"task": "first task"}),))
    if index <= 5 and tools:
        task = f"{_HISTORICAL_TASK_LABEL}\nreply {index}"
        return Step(calls=(Call(0, {"task": task}),))
    return Step(deltas=("Replied.",))


def _each_twice(index: int, tools: list[str]) -> Step:
    """A call to each agent; then "Paris" to each, which answers an agent that
    asks and is a new call to the others; then text."""

    agents = [
        position
        for position, name in enumerate(tools)
        if name not in ("request_user_input", "surface_agent_questions")
    ]
    if index < 2 and agents:
        task = "Paris" if index else "first task"
        return Step(calls=tuple(Call(position, {"task": task}) for position in agents))
    return Step(deltas=("Answered.",))


def _ask_user(index: int, tools: list[str]) -> Step:
    """``request_user_input`` with two choices, then the answer."""

    if index == 0 and ASK in tools:
        return Step(
            calls=(
                Call(ASK, {"question": "Which city?", "choices": ["Paris", "Rome"]}),
            )
        )
    return Step(deltas=("Thanks.",))


def _ask_and_call(index: int, tools: list[str]) -> Step:
    """``request_user_input`` and an agent call in one batch, then text."""

    if index == 0 and ASK in tools:
        return Step(
            calls=(
                Call(ASK, {"question": "Which city?"}),
                Call(0, {"task": "first task"}),
            )
        )
    return Step(deltas=("Both done.",))


def _ask_while_presented(index: int, tools: list[str]) -> Step:
    """A call; then ``request_user_input`` while its question is presented;
    then text."""

    if index == 0 and tools:
        return Step(calls=(Call(0, {"task": "first task"}),))
    if index == 1 and ASK in tools:
        return Step(calls=(Call(ASK, {"question": "Which city?"}),))
    return Step(deltas=("Gave up.",))


SCRIPTS: dict[str, Script] = {
    "text": _text,
    "one_call": _one_call,
    "call_each": _call_each,
    "two_batches": _two_batches,
    "unknown_tool": _unknown_tool,
    "budget": _budget,
    "five_calls": _five_calls,
    "two_calls": _two_calls,
    "held_text": _held_text,
    "held_call": _held_call,
    "retry": _retry,
    "retry_always": _retry_always,
    "no_provider": _no_provider,
    **_FILES,
    "surface": _surface,
    "surface_then_reply": _surface_then_reply,
    "reply": _reply,
    "each_twice": _each_twice,
    "ask_user": _ask_user,
    "ask_and_call": _ask_and_call,
    "ask_while_presented": _ask_while_presented,
}
