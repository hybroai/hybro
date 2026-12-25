"""The editor's agent mentions in a stored message."""

from __future__ import annotations

from common.utils.context_utils import agent_mentions, clean_mention_format

CODE = "add(List<@NonNull String> a) { if (n || n > 9) {} }"


def test_code_that_only_looks_like_a_mention_is_kept():
    text = f"<@74f1b36c|Pi (hybro)> {CODE}"

    assert agent_mentions(text) == [("74f1b36c", "Pi (hybro)")]
    assert clean_mention_format(text) == f"@Pi (hybro) {CODE}"
