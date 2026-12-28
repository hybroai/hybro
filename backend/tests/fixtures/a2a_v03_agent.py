# /// script
# requires-python = ">=3.12"
# dependencies = ["a2a-sdk[http-server]==0.3.25", "uvicorn"]
#
# [tool.uv]
# exclude-newer = "2026-12-01T00:00:00Z"
# ///
"""A real A2A 0.3 agent that answers ``legacy:<text>``.

``tests/test_a2a_v03_compat_smoke.py`` calls it. It runs in an environment of
its own, because the backend's a2a-sdk 1.x has the same module name:

    uv run --script tests/fixtures/a2a_v03_agent.py 7901
"""

import sys

import uvicorn
from a2a.server.agent_execution import AgentExecutor
from a2a.server.apps import A2AStarletteApplication
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentSkill, Part, TextPart
from a2a.utils import new_task


class LegacyEcho(AgentExecutor):
    async def execute(self, context, event_queue):
        task = context.current_task or new_task(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        text = f"legacy:{context.get_user_input()}"
        await updater.complete(
            updater.new_agent_message([Part(root=TextPart(text=text))])
        )

    async def cancel(self, context, event_queue):
        raise NotImplementedError


port = int(sys.argv[1])
card = AgentCard(
    name="Legacy Echo",
    description="An A2A 0.3 agent",
    url=f"http://127.0.0.1:{port}/",
    version="1.0.0",
    protocol_version="0.3.0",
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    capabilities=AgentCapabilities(streaming=False),
    skills=[AgentSkill(id="echo", name="Echo", description="Echo", tags=["echo"])],
)
handler = DefaultRequestHandler(
    agent_executor=LegacyEcho(), task_store=InMemoryTaskStore()
)
app = A2AStarletteApplication(agent_card=card, http_handler=handler).build()
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
