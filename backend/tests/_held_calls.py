"""Frozen held calls (``fixtures/held_calls``); ``README.md`` there says how."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).parent / "fixtures" / "held_calls"


def held_call_document(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


QUESTION_TEXTS = held_call_document("question_texts")
