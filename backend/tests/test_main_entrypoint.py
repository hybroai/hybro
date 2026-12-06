"""A checkout's ``python main.py`` entry point."""

from __future__ import annotations

from typing import Any

import uvicorn

import main


def test_main_bounds_the_graceful_shutdown_as_the_image_does(monkeypatch):
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs))
    )

    main.main()

    [(args, kwargs)] = calls
    assert args == ("main:app",)
    # An open event stream would otherwise hold the stop with no bound; the
    # image passes the same value (BACKEND_GRACEFUL_SHUTDOWN_SECONDS).
    assert kwargs["timeout_graceful_shutdown"] == 5
