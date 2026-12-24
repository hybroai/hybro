"""The editor's agent mentions in a stored message."""

from __future__ import annotations

from common.utils.context_utils import clean_mention_format, split_agent_mentions

CODE = "add(List<@NonNull String> a) { if (n || n > 9) {} }"


def test_code_that_only_looks_like_a_mention_is_kept():
    text = f"<@74f1b36c|Pi (hybro)> {CODE}"

    assert split_agent_mentions(text) == (CODE, [("74f1b36c", "Pi (hybro)")])
    assert clean_mention_format(text) == f"@Pi (hybro) {CODE}"
