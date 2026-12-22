from __future__ import annotations

TERMINAL_TASK_STATES = frozenset({"completed", "failed", "canceled"})
ACTIVE_TASK_STATES = frozenset({"submitted", "working"})

STATE_SUBMITTED = "submitted"
STATE_WORKING = "working"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_CANCELED = "canceled"
