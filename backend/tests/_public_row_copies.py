"""The two copies of the code that writes public tool and decision rows.

The core's writes the rows of a Step's Room, the bundled orchestrator's the
rows of a chat Room. A test of what a row may show runs on both.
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
        pytest.param(_copy("execution.orchestrator"), id="core"),
        pytest.param(_copy("chat.orchestrator.contracts"), id="chat"),
    ],
)

__all__ = ["on_both_copies"]
