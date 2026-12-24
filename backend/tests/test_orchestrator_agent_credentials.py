"""The orchestrator's outbound A2A calls carry the registered agent's token."""

from typing import Any

import pytest

from common.dto.agent import AgentInfo
from orchestrator_composition import bind_agent_credentials

CARD = {"name": "Writer", "url": "http://agent.test/"}


def _recording_send(calls: list[dict[str, Any]]):
    async def send(card, message, **kwargs):
        calls.append({"card": card, "message": message, **kwargs})
        return "ok"

    return send


class _Registry:
    def __init__(self, info: AgentInfo | None) -> None:
        self.info = info
        self.lookups: list[str] = []

    async def get_agent_by_url(self, url: str) -> AgentInfo | None:
        self.lookups.append(url)
        return self.info


@pytest.mark.asyncio
async def test_adds_the_registered_token_to_card_calls():
    calls: list[dict[str, Any]] = []
    registry = _Registry(AgentInfo(agent_id="a", bearer_token="tok"))

    bound = bind_agent_credentials(_recording_send(calls), registry)
    assert await bound(CARD, {"parts": []}, timeout=5) == "ok"

    assert registry.lookups == ["http://agent.test/"]
    assert calls[0]["bearer_token"] == "tok"
    assert calls[0]["card"] is CARD


@pytest.mark.asyncio
async def test_card_fetch_looks_up_the_url_argument():
    calls: list[dict[str, Any]] = []
    registry = _Registry(AgentInfo(agent_id="a", bearer_token="tok"))
    seen: list[str] = []

    async def fetch(url, **kwargs):
        seen.append(url)
        calls.append(kwargs)
        return CARD

    bound = bind_agent_credentials(fetch, registry, url_from_argument=True)
    await bound("http://agent.test/", timeout=5)

    assert seen == ["http://agent.test/"]
    assert registry.lookups == ["http://agent.test/"]
    assert calls[0]["bearer_token"] == "tok"


@pytest.mark.asyncio
async def test_interface_url_is_used_when_the_card_has_no_top_level_url():
    calls: list[dict[str, Any]] = []
    registry = _Registry(AgentInfo(agent_id="a", bearer_token="tok"))
    card = {"supportedInterfaces": [{"url": "http://iface.test/rpc"}]}

    await bind_agent_credentials(_recording_send(calls), registry)(
        card, {"parts": []}, timeout=5
    )

    assert registry.lookups == ["http://iface.test/rpc"]
    assert calls[0]["bearer_token"] == "tok"


@pytest.mark.asyncio
async def test_no_registered_token_adds_nothing():
    calls: list[dict[str, Any]] = []
    registry = _Registry(AgentInfo(agent_id="a", bearer_token=None))

    await bind_agent_credentials(_recording_send(calls), registry)(
        CARD, {"parts": []}, timeout=5
    )
    await bind_agent_credentials(_recording_send(calls), _Registry(None))(
        CARD, {"parts": []}, timeout=5
    )

    assert all("bearer_token" not in call for call in calls)


@pytest.mark.asyncio
async def test_explicit_token_wins_over_the_registry():
    calls: list[dict[str, Any]] = []
    registry = _Registry(AgentInfo(agent_id="a", bearer_token="registry"))

    await bind_agent_credentials(_recording_send(calls), registry)(
        CARD, {"parts": []}, timeout=5, bearer_token="caller"
    )

    assert calls[0]["bearer_token"] == "caller"


def test_registry_without_url_lookup_leaves_the_function_untouched():
    async def send(card, message, **kwargs):
        return "ok"

    assert bind_agent_credentials(send, object()) is send


@pytest.mark.asyncio
async def test_lookup_failure_propagates_to_the_caller():
    class Broken:
        async def get_agent_by_url(self, url: str) -> AgentInfo | None:
            raise RuntimeError("registry down")

    with pytest.raises(RuntimeError, match="registry down"):
        await bind_agent_credentials(_recording_send([]), Broken())(
            CARD, {"parts": []}, timeout=5
        )


@pytest.mark.asyncio
async def test_streaming_calls_stay_async_iterators_with_the_token():
    class StreamRegistry:
        def __init__(self) -> None:
            self.lookups: list[str] = []

        async def get_agent_by_url(self, url: str) -> AgentInfo | None:
            self.lookups.append(url)
            return AgentInfo(agent_id="a", bearer_token="tok")

    async def stream_message(card, message, **kwargs):
        yield {"k": kwargs.get("bearer_token")}

    registry = StreamRegistry()
    bound = bind_agent_credentials(stream_message, registry)

    frames = [frame async for frame in bound(CARD, {"parts": []})]

    assert frames == [{"k": "tok"}]
    assert registry.lookups == ["http://agent.test/"]


@pytest.mark.asyncio
async def test_advertised_card_urls_are_tried_until_one_has_a_token():
    class OneMatchRegistry:
        def __init__(self) -> None:
            self.lookups: list[str] = []

        async def get_agent_by_url(self, url: str) -> AgentInfo | None:
            self.lookups.append(url)
            if url == "http://iface.test/rpc":
                return AgentInfo(agent_id="a", bearer_token="tok")
            return None

    calls: list[dict[str, Any]] = []
    registry = OneMatchRegistry()
    card = {
        "url": "http://base.test/rpc",
        "supportedInterfaces": [
            {"url": "http://iface.test/rpc", "protocolVersion": "1.0"}
        ],
        "additionalInterfaces": [{"url": "http://extra.test/rpc"}],
    }

    await bind_agent_credentials(_recording_send(calls), registry)(
        card, {"parts": []}, timeout=5
    )

    # The base URL is checked first, the interface URL next, and the lookup
    # stops once a token is found.
    assert registry.lookups == ["http://base.test/rpc", "http://iface.test/rpc"]
    assert calls[0]["bearer_token"] == "tok"
