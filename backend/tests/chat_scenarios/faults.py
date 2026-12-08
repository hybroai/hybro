"""Test-only faults at named points of the rig app's chat turns.

The rig writes ``<HYBRO_HOME>/faults/<point>.kill`` to make the app exit at
once (as a SIGKILL would) the next time a turn reaches ``point``, or
``<point>.raise`` to make it raise there while the file exists. Some states
a restart must recover cannot be hit reliably by a signal from outside;
these points hit them every time. ``serve.py`` installs them; nothing in
the app imports this module.

Points:

- ``settling``: the write that moves a turn to ``settling``.
- ``final_turn_end``: the final answer's ``turn_end`` frame.
- ``final_answer``: the answer's frame, after the final message is stored.
- ``settle``: the ``run_settled`` frame.
- ``read_due``: a waiting batch's loop, before its 60-s reads.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _directory() -> Path:
    return Path(os.environ["HYBRO_HOME"]) / "faults"


def fault(point: str) -> None:
    """Exit or raise at ``point`` when the rig armed it."""

    directory = _directory()
    kill = directory / f"{point}.kill"
    if kill.exists():
        kill.unlink(missing_ok=True)
        os._exit(137)
    if (directory / f"{point}.raise").exists():
        raise RuntimeError(f"rig fault at {point}")


def _before(point: str, method: Callable[..., Any], when=None) -> Callable[..., Any]:
    @functools.wraps(method)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        if when is None or when(*args, **kwargs):
            fault(point)
        return await method(*args, **kwargs)

    return wrapped


def install() -> None:
    from chat.orchestrator import steps
    from chat.orchestrator.frames import FrameWriter
    from chat.orchestrator.host import ChatTurnHost

    ChatTurnHost._write = _before(  # type: ignore[method-assign]
        "settling",
        ChatTurnHost._write,
        lambda host, change: change.get("status") == "settling",
    )
    FrameWriter.run_event = _before(  # type: ignore[method-assign]
        "final_turn_end",
        FrameWriter.run_event,
        lambda writer, turn, event, catalog: (
            event.event_type == "turn_completed"
            and event.payload.get("status") == "completed"
        ),
    )
    FrameWriter.final_answer = _before(  # type: ignore[method-assign]
        "final_answer", FrameWriter.final_answer
    )
    FrameWriter.settle = _before("settle", FrameWriter.settle)  # type: ignore[method-assign]
    steps._read_due = _before("read_due", steps._read_due)  # type: ignore[attr-defined]


__all__ = ["fault", "install"]
