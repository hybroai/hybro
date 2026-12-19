"""The code that writes public tool and decision rows of a chat Room.

The core's copy went with the old step path; only the bundled orchestrator's
copy is left. ``on_both_copies`` keeps its name for the tests that use it and
runs them on the chat copy.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

_NAMES = {
    "lifecycle": ("SessionEvent",),
    "models": (
        "FrozenToolCatalogEntry",
        "FrozenToolCatalogSnapshot",
        "ToolBindingRef",
        "ToolDefinition",
    ),
    "public_projection": ("PublicProjectionTranslator",),
    "public_summaries": ("PublicSummaryRegistry",),
}


def _copy(package: str) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            name: getattr(importlib.import_module(f"{package}.{module}"), name)
            for module, names in _NAMES.items()
            for name in names
        }
    )


on_both_copies = pytest.mark.parametrize(
    "rows",
    [
        pytest.param(_copy("chat.orchestrator.contracts"), id="chat"),
    ],
)

__all__ = ["on_both_copies"]
