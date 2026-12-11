"""The scenario rig's app subprocess: ``python -m tests.chat_scenarios.serve
--port N --script-module M --record PATH [--orchestrator-origin URL]``, run
with cwd ``backend/``.

The app's bundled orchestrator gets the scripted model as its gateway (the
kernel keeps the real one), calls its own port (through the rig's fault
proxy when ``--orchestrator-origin`` names it), and the test-only routes are
mounted. It imports nothing from ``tests.fakes``: the app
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
    parser.add_argument("--orchestrator-origin", default=None)
    arguments = parser.parse_args()
    port = arguments.port
    origin = arguments.orchestrator_origin or f"http://127.0.0.1:{port}"

    import main
    from tests.chat_scenarios import faults
    from tests.chat_scenarios.routes import router
    from tests.chat_scenarios.scripted_model import ScriptedGateway

    faults.install()
    uvicorn.run(
        main.create_app(
            llm_turn_gateway=ScriptedGateway(arguments.script_module, arguments.record),
            orchestrator_origin=origin,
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
