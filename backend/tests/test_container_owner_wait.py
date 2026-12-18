"""How the composition root builds the wait for the owner.

``approval`` applies a stored answer in its first pass after a start, and the
unstarted sweep reads the waiting Steps in the same pass: both need
``OwnerWait`` and its store before it. A Run needs the orchestrator, which is
built much later, so starts are enabled last.
"""

from __future__ import annotations

import inspect

import container

SOURCE = inspect.getsource(container._runtime_lifespan)


def at(text: str) -> int:
    assert SOURCE.count(text) == 1, text
    return SOURCE.index(text)


def test_the_wait_exists_before_the_first_pass_over_stored_answers():
    built = at("owner_wait = OwnerWait(")
    bound = at("hitl_manager.bind_step_questions(owner_wait)")

    assert at("await session_repository.copy_requests_to_steps()") < built
    assert at("execution_facade.bind_user_message_runs(") < bound
    assert built < bound < at("await stale_task_checker.start()")
    assert bound < at("await stale_task_checker.check_stale_tasks()")


def test_the_unstarted_sweep_reads_the_waiting_steps():
    assert at("holds=session_repository,") < at(
        "await stale_task_checker.check_stale_tasks()"
    )


def test_starts_are_enabled_once_execution_can_run_them():
    enabled = at("owner_wait.enable_starts()")

    for needed in (
        "execution_facade.bind_orchestrator_router(orchestrator_router)",
        "execution_facade.bind_active_run_reader(active_runs)",
        "await orchestrator_recovery_job.start()",
    ):
        assert at(needed) < enabled
    # The sweep starts what was approved before.
    assert enabled < at("await _session_close_sweep.start()")


def test_the_session_sweep_runs_the_owner_wait_pass():
    assert at("finish_owner_waits=owner_wait.finish_due,") > 0
