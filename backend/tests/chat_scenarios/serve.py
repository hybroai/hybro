"""The scenario rig's app subprocess: ``python -m tests.chat_scenarios.serve
--port N --script-module M --record PATH``, run with cwd ``backend/``.

The app's bundled orchestrator gets the scripted model as its gateway (the
kernel keeps the real one), calls this process's own port, and the test-only
send route is mounted. It imports nothing from ``tests.fakes``: the app
reads the rig's own ``HYBRO_HOME``, not the test suite's synthetic
configuration.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn


def run() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--script-module", required=True)
    parser.add_argument("--record", type=Path, required=True)
    arguments = parser.parse_args()
    port = arguments.port

    import main
    from tests.chat_scenarios.routes import router
    from tests.chat_scenarios.scripted_model import ScriptedGateway

    uvicorn.run(
        main.create_app(
            llm_turn_gateway=ScriptedGateway(arguments.script_module, arguments.record),
            orchestrator_origin=f"http://127.0.0.1:{port}",
            extra_routes=[router],
        ),
        host="127.0.0.1",
        port=port,
        timeout_graceful_shutdown=5,
        access_log=False,
        log_config=None,
    )


if __name__ == "__main__":
    run()
