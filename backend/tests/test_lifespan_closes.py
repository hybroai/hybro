"""Two needs of the closes that ``test_lifespan.py`` does not hold."""

from __future__ import annotations

import pytest

from tests._lifespan_rig import lifespan_rig


@pytest.fixture
async def rig(monkeypatch, tmp_path):
    async with lifespan_rig(monkeypatch, tmp_path) as rig:
        yield rig


async def test_an_install_without_bundled_agents_starts_and_stops(rig):
    """An empty manifest is a valid setting: there is no such service to close."""
    rig.settings["bundled_agents_manifest"] = ""

    await rig.start()
    await rig.stop()

    assert "begin bundled agents start" not in rig.log
    assert "begin bundled agents stop" not in rig.log
    assert "end mongo close" in rig.log
    assert rig.left_open() == []
    assert rig.mongo.refused == []


async def test_a_stop_drains_the_room_streams_before_it_stops_the_step_path(rig):
    """A request that is still open while the drain waits may use the step path."""
    await rig.start()
    await rig.state.delivery_facade.open_connection("room-1")

    await rig.stop()

    assert rig.log.index("end delivery drain") < rig.log.index("begin questions stop")
