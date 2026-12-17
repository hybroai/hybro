"""Tool names and result checks.

Copied from ``execution/orchestrator/tools.py``; the package may not import it.
"""

from __future__ import annotations

from hashlib import sha256

from .models import ToolCall, ToolResult


class ToolCorrelationError(ValueError):
    """Raised when an observation does not belong to its requested tool call."""


def validate_tool_result_correlation(call: ToolCall, result: ToolResult) -> None:
    """Require stable call and tool identity across execution."""

    if result.call_id != call.call_id or result.tool_name != call.tool_name:
        raise ToolCorrelationError("ToolResult does not correlate to ToolCall")


def deterministic_tool_name(agent_id: str, skill_id: str | None = None) -> str:
    """The catalog's name for an Agent's tool: one per skill, or the whole Agent.

    The catalog assembler names each tool with it, and the passthrough kernel
    finds a step's named skill by it.
    """
    agent_hash = sha256(agent_id.encode()).hexdigest()[:20]
    if skill_id:
        skill_hash = sha256(skill_id.encode()).hexdigest()[:20]
        return f"agent_{agent_hash}_{skill_hash}"
    return f"agent_{agent_hash}"
