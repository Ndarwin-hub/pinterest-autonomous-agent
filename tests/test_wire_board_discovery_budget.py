import asyncio
from types import SimpleNamespace

import pytest

from wire_board_org import apply_agent_wiring


def make_agent(calls):
    async def research_product(*args, **kwargs):
        return {}

    async def run_composio_tool(slug, arguments, retries=2):
        calls.append((slug, arguments, retries))
        return {"products": [{"asin": "B012345678"}]}

    async def publish_and_verify(*args, **kwargs):
        return {"verified": True}

    return SimpleNamespace(
        research_product=research_product,
        run_composio_tool=run_composio_tool,
        publish_and_verify=publish_and_verify,
    )


def test_amazon_discovery_is_allowed_with_one_call_budget_outside_publish_job():
    calls = []
    agent = make_agent(calls)
    apply_agent_wiring(agent)

    result = asyncio.run(
        agent.run_composio_tool(
            "COMPOSIO_SEARCH_AMAZON",
            {"query": "USB charger", "amazon_domain": "amazon.com", "page": 1},
            retries=2,
        )
    )

    assert result["products"][0]["asin"] == "B012345678"
    assert len(calls) == 1
    assert calls[0][0] == "COMPOSIO_SEARCH_AMAZON"
    assert calls[0][2] == 0


def test_other_composio_calls_remain_blocked_outside_publish_job():
    calls = []
    agent = make_agent(calls)
    apply_agent_wiring(agent)

    with pytest.raises(RuntimeError, match="outside managed job budget"):
        asyncio.run(agent.run_composio_tool("PINTEREST_LIST_BOARDS", {}, retries=0))

    assert calls == []



def test_just_one_api_search_is_allowed_with_its_own_one_call_budget():
    calls = []
    agent = make_agent(calls)
    apply_agent_wiring(agent)

    result = asyncio.run(
        agent.run_composio_tool(
            "JUST_ONE_API_AMAZON_SEARCH_PRODUCTS",
            {"keyword": "USB charger", "country": "US", "page": 1},
            retries=2,
        )
    )

    assert result["products"][0]["asin"] == "B012345678"
    assert len(calls) == 1
    assert calls[0][0] == "JUST_ONE_API_AMAZON_SEARCH_PRODUCTS"
    assert calls[0][2] == 0
