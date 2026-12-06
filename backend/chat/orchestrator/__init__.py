"""The bundled orchestrator: room chat's planner, a client of the Client API.

It plans in the chat process and runs every agent call as a Step through
``POST /sessions/messages``, as any client does. Nothing reaches it until
PR 3 of B1 wires it to the rooms routes. Its line: it imports only from
``chat``, ``common``, ``conversation``, ``dal``, ``llm_gateway``, ``models``
and ``room_files``, plus the listed debt
(``tests/test_chat_orchestrator_boundary.py``).

This file exports nothing: the composition root imports the package's
facade module directly.
"""
