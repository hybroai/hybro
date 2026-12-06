"""The scenario rig's fixture: one app subprocess per module, against a
throwaway replica-set MongoDB named by ``HYBRO_TEST_MONGO_URL``.

Nothing heavy is imported at module level, and the ``CI`` check lives only in
the fixture's setup: the backend job sets ``CI`` and deselects
``integration``, so it never reaches the check.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def rig(tmp_path_factory):
    mongo_url = os.environ.get("HYBRO_TEST_MONGO_URL")
    if not mongo_url:
        if os.environ.get("CI"):
            pytest.fail("HYBRO_TEST_MONGO_URL must name a replica-set MongoDB in CI")
        pytest.skip("set HYBRO_TEST_MONGO_URL to a throwaway replica-set MongoDB")

    from tests.chat_scenarios.rig import Rig

    rig = Rig(mongo_url=mongo_url, home=tmp_path_factory.mktemp("rig-home"))
    try:
        await rig.start()
        yield rig
    finally:
        await rig.stop()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    rig = getattr(item, "funcargs", {}).get("rig")
    if report.failed and rig is not None:
        report.sections.append(("chat scenario app log (tail)", rig.log_tail()))
    return report
