"""The one decision function: the state a client reads.

A Step's stored state maps to the released ``state`` and ``reason``; a
Session reads ``closed``, else a waiting Step's state, else ``working`` while
a Step runs, else its latest Step's state, ``open`` with none.
"""

from __future__ import annotations

from collections.abc import Sequence

from models.session import SessionState

Released = tuple[SessionState, str | None]

_WAITING = ("waiting_on_owner", "waiting_on_client")


def released_state(state: str, error_code: str | None, rule_id: str | None) -> Released:
    if state == "waiting_on_owner":
        return "waiting_on_owner", None
    if state == "denied":
        if error_code == "refused_by_owner":
            return "rejected", None
        return "denied", f"The owner's check rule {rule_id} denied this agent call."
    if state == "done":
        return "completed", None
    if state == "failed":
        return "failed", error_code
    if state == "canceled":
        # The error code is who canceled it.
        if error_code == "session_closed":
            return "closed", None
        return "failed", f"canceled:{error_code}"
    return "working", None


def session_state(status: str, steps: Sequence[Released]) -> Released:
    """``steps`` oldest first."""
    if status == "closed":
        return "closed", None
    for waiting in _WAITING:
        if any(state == waiting for state, _reason in steps):
            return waiting, None
    if any(state == "working" for state, _reason in steps):
        return "working", None
    if not steps:
        return "open", None
    return steps[-1]


__all__ = ["Released", "released_state", "session_state"]
