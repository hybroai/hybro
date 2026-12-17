"""The bundled orchestrator: room chat's planner, a client of the Client API.

It plans in the chat process and runs every agent call as a Step through
``POST /sessions/messages``, as any client does. Its line: it imports only from
``chat``, ``common``, ``conversation``, ``dal``, ``llm_gateway``, ``models``
and ``room_files`` (``tests/test_chat_orchestrator_boundary.py``).

``loop/`` is the model loop. ``contracts/`` holds the package's own copies of
the core's types and rules; ``tests/test_shared_copies.py`` runs the same cases
on both.

This file exports nothing: the composition root imports the package's
facade module directly.
"""
