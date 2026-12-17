"""Cases for the rules that the core and the bundled orchestrator both have.

Each case has its expected value written out, so the same list can run on
every copy of a rule (``tests/test_shared_copies.py``). The sanitizer's own
cases are in ``tests/test_public_text_sanitizer.py``.
"""

from __future__ import annotations

from typing import Any

_REQUEST: dict[str, Any] = {
    "conversation_id": "room-1",
    "sender_id": "user-1",
    "sender_name": "Display Name",
    "client_request_id": "request-1",
    "message": {"room_id": "room-1", "message_content": {"message_text": "hello"}},
}
_QUOTE = {
    "text": " quoted ",
    "source_message_id": "source-1",
    "source_kind": "agent",
    "sender_display_name": "Agent One",
    "source_agent_id": "agent-1",
}

# The fingerprint is stored with a user message and compared on a retry. The
# cases: a request, and the digest a stored message already holds for it.
FINGERPRINT_CASES: list[tuple[str, dict[str, Any], str]] = [
    (
        # The pinned value of tests/test_persisted_fingerprint_golden.py.
        "supervisor-mention-quote",
        {
            **_REQUEST,
            "message": {
                "room_id": "room-1",
                "message_id": "draft-1",
                "related_message_id": "parent-1",
                "message_content": {"message_text": "hello"},
                "quote": _QUOTE,
            },
            "attachments": [{"file_id": "file-1"}],
            "inline_file_ids": ["file-2"],
            "parent_message_id": "parent-1",
            "mode": "supervisor",
            "agent_scope": {"source": "mention", "agent_ids": ["agent-2", "agent-1"]},
        },
        "b08be579f42cf259c5126c75f160b66991a5183b2bbdf09134aaa7b3bf4f1e7e",
    ),
    (
        "direct",
        {**_REQUEST, "mode": "direct"},
        "cf1eb6d06cca6beb913bde17b9da92f10d434bb8365e46ff0ea92705250405e2",
    ),
    (
        "direct-all-agents",
        {**_REQUEST, "mode": "direct", "agent_scope": {"source": "all_agents"}},
        "717d41ace1b3ed0c38ba951a66165559baf55da3abae0b82357f09bbd780131f",
    ),
    (
        "supervisor-saved-group",
        {
            **_REQUEST,
            "mode": "supervisor",
            "agent_scope": {"source": "saved_group", "group_id": "group-1"},
        },
        "051c52096fcf766dc0d5a3bcbdb4500a47b6fc4e87f3350992987eeb83dada78",
    ),
    (
        "direct-skill-and-time-limit",
        {
            **_REQUEST,
            "mode": "direct",
            "skill_id": "hotels",
            "time_limit_seconds": 120,
        },
        "7a1ebd2c2c82052d7e14bf6c55f53ba7e08d2611566324826aa7bc6aabcdfbc5",
    ),
    (
        "direct-unicode-attachments",
        {
            **_REQUEST,
            "mode": "direct",
            "message": {
                "room_id": "room-1",
                "message_content": {
                    "message_text": "你好",
                    "attachments": [{"file_id": "file-3"}, {"file_id": "file-3"}],
                },
            },
        },
        "8db4eb33b2d7ff874fd2ce90585c9a91ebaf455ccf21eaeadb1472ff27300e9f",
    ),
]

# Tool arguments, the length limit, the configured secrets, and the summary a
# room frame shows for the call.
REQUEST_SUMMARY_CASES: list[tuple[str, Any, int, tuple[str, ...], str]] = [
    ("plain", {"task": "  Check the weather "}, 100, (), "Check the weather"),
    ("cut", {"task": "abcdef"}, 4, (), "abcd"),
    ("no-task", {"question": "Which city?"}, 100, (), ""),
    ("blank", {"task": "   "}, 100, (), ""),
    ("not-text", {"task": {"city": "Rome"}}, 100, (), ""),
    ("not-an-object", ["task"], 100, (), ""),
    (
        "secret",
        {"task": "use top-secret now"},
        100,
        ("top-secret",),
        "use [REDACTED] now",
    ),
    # The secret goes before the cut, so no part of it can show.
    ("secret-at-the-cut", {"task": "use top-secret"}, 8, ("top-secret",), "use [RED"),
    (
        "token",
        {"task": "with Bearer ab12cd34ef56gh78"},
        100,
        (),
        "with [REDACTED]",
    ),
]

# A tool's name is stored in a turn's catalog and in its model messages.
TOOL_NAME_CASES: list[tuple[str, str | None, str]] = [
    ("agent-a", None, "agent_a51d7389ba2cb760d233"),
    ("agent-1", "flights", "agent_6ff3b3bd11c44cac620c_c8cf489ed229d3a214f1"),
    (
        "private-owner/agent",
        "skill with spaces",
        "agent_3055a2ac57ed0eaca4f9_2e1f71938c82b3e6dcfe",
    ),
    ("代理", "", "agent_5e84ea61e8386af724d8"),
]

__all__ = ["FINGERPRINT_CASES", "REQUEST_SUMMARY_CASES", "TOOL_NAME_CASES"]
