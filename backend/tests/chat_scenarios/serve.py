"""The scenario rig's app subprocess: ``python -m tests.chat_scenarios.serve
--port N``, run with cwd ``backend/``.

It imports nothing from ``tests.fakes``: the app reads the rig's own
``HYBRO_HOME``, not the test suite's synthetic configuration.
"""

from __future__ import annotations

import argparse

import uvicorn


def run() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    port = parser.parse_args().port

    import main

    uvicorn.run(
        main.create_app(),
        host="127.0.0.1",
        port=port,
        timeout_graceful_shutdown=5,
        access_log=False,
        log_config=None,
    )


if __name__ == "__main__":
    run()
