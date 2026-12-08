"""The scripted model's scripts, by name (``[scenario:<name>:<n>]``).

Each is a function of the model-turn index and the request's tool names.
A request with no tools (the wrap-up turn) always gets text.
"""

from __future__ import annotations

from tests.chat_scenarios.scripted_model import Call, Script, Step


def _text(index: int, tools: list[str]) -> Step:
    return Step(deltas=("Hello", ", ", "world."))


def _one_call(index: int, tools: list[str]) -> Step:
    if index == 0 and tools:
        return Step(calls=(Call(0, {"task": "first task"}),))
    return Step(deltas=("All done.",))


def _call_each(index: int, tools: list[str]) -> Step:
    """One call to each tool in one batch, then the answer."""

    if index == 0 and tools:
        return Step(
            calls=tuple(
                Call(position, {"task": f"task {position}"})
                for position in range(len(tools))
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


SCRIPTS: dict[str, Script] = {
    "text": _text,
    "one_call": _one_call,
    "call_each": _call_each,
    "two_batches": _two_batches,
    "unknown_tool": _unknown_tool,
    "budget": _budget,
    "five_calls": _five_calls,
    "held_text": _held_text,
    "held_call": _held_call,
    "retry": _retry,
    "retry_always": _retry_always,
    "no_provider": _no_provider,
}
