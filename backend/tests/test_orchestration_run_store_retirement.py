"""C2 step 2: the first-generation orchestration run store is retired."""

from __future__ import annotations

import inspect


def test_container_no_longer_references_the_first_generation_run_store():
    import container

    source = inspect.getsource(container)

    assert "orchestration_runs" not in source
    assert "orchestration_run_events" not in source
    assert "MongoOrchestrationRunStore" not in source
