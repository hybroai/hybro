"""Shared job name constants for leader election.

Import these instead of using string literals to prevent typo-related bugs.
Keep this list in sync with the ``release_all`` call in ``main.py``.
"""

ORPHANED_UPLOAD_CLEANER = "orphaned_upload_cleaner"
AGENT_HEALTH_CHECKER = "agent_health_checker"

ALL_JOB_NAMES: list[str] = [
    ORPHANED_UPLOAD_CLEANER,
    AGENT_HEALTH_CHECKER,
]
