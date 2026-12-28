"""The scenario rig's fixture: one app subprocess per module, against a
throwaway replica-set MongoDB named by ``HYBRO_TEST_MONGO_URL``.

Nothing heavy is imported at module level, and the ``CI`` check lives only in
the fixture's setup: the backend job sets ``CI`` and deselects
``integration``, so it never reaches the check.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

# The second configuration's limits (plan 14.1): a 10-s ``fast`` deadline
# and sequential ``ultimate`` calls.
LIMITS = {
    "orchestrator_fast_deadline_seconds": 10,
    "orchestrator_ultimate_tool_execution": "sequential",
}


async def _started(tmp_path_factory, backend):
    from tests._core_mongo import replica_url
    from tests.chat_scenarios.rig import Rig

    rig = Rig(
        mongo_url=replica_url(),
        home=tmp_path_factory.mktemp("rig-home"),
        backend=backend,
    )
    try:
        await rig.start()
        yield rig
    finally:
        await rig.stop()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def rig(tmp_path_factory):
    async for started in _started(tmp_path_factory, None):
        yield started


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def limits_rig(tmp_path_factory):
    """The app with the second configuration, in its own subprocess."""

    async for started in _started(tmp_path_factory, LIMITS):
        yield started


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    funcargs = getattr(item, "funcargs", {})
    rig = funcargs.get("rig") or funcargs.get("limits_rig")
    if rig is not None:
        rig.mark_log()
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    funcargs = getattr(item, "funcargs", {})
    rig = funcargs.get("rig") or funcargs.get("limits_rig")
    if report.failed and rig is not None:
        report.sections.append(("chat scenario app log (tail)", rig.log_tail()))
        report.sections.append(("chat scenario failure dump", rig.failure_dump()))
    return report
