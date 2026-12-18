import asyncio

import runtime_hardening


class FakeResponse:
    status_code = 200
    text = "{}"

    @staticmethod
    def json():
        return {"data": {"ok": True}}


class FakeClient:
    captured = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        self.captured.append({"url": url, "payload": json})
        return FakeResponse()


def test_search_tool_does_not_inherit_connected_entity(monkeypatch):
    FakeClient.captured = []
    monkeypatch.setattr(runtime_hardening.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("COMPOSIO_API_KEY", "test-key")
    monkeypatch.setenv("COMPOSIO_ENTITY_ID", "connected-entity")
    monkeypatch.delenv("COMPOSIO_ACCOUNT_COMPOSIO_SEARCH_AMAZON", raising=False)

    result = asyncio.run(
        runtime_hardening._direct_composio_execute(
            "COMPOSIO_SEARCH_AMAZON",
            {"query": "USB charger", "amazon_domain": "amazon.com", "page": 1},
            retries=0,
        )
    )

    assert result == {"ok": True}
    payload = FakeClient.captured[-1]["payload"]
    assert "user_id" not in payload
    assert "connected_account_id" not in payload


def test_connected_pinterest_tool_keeps_entity_routing(monkeypatch):
    FakeClient.captured = []
    monkeypatch.setattr(runtime_hardening.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("COMPOSIO_API_KEY", "test-key")
    monkeypatch.setenv("COMPOSIO_ENTITY_ID", "connected-entity")
    monkeypatch.delenv("COMPOSIO_PINTEREST_ACCOUNT_ID", raising=False)

    asyncio.run(
        runtime_hardening._direct_composio_execute(
            "PINTEREST_LIST_BOARDS",
            {"page_size": 1},
            retries=0,
        )
    )

    payload = FakeClient.captured[-1]["payload"]
    assert payload["user_id"] == "connected-entity"
    assert "connected_account_id" not in payload


def test_connected_account_fallback_is_used_without_entity(monkeypatch):
    FakeClient.captured = []
    monkeypatch.setattr(runtime_hardening.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("COMPOSIO_API_KEY", "test-key")
    monkeypatch.delenv("COMPOSIO_ENTITY_ID", raising=False)
    monkeypatch.setenv("COMPOSIO_PINTEREST_ACCOUNT_ID", "pinterest-account")

    asyncio.run(
        runtime_hardening._direct_composio_execute(
            "PINTEREST_LIST_BOARDS",
            {"page_size": 1},
            retries=0,
        )
    )

    payload = FakeClient.captured[-1]["payload"]
    assert payload["connected_account_id"] == "pinterest-account"
    assert "user_id" not in payload



def test_explicit_just_one_api_account_overrides_entity_id(monkeypatch):
    FakeClient.captured = []
    monkeypatch.setattr(runtime_hardening.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("COMPOSIO_API_KEY", "test-key")
    monkeypatch.setenv("COMPOSIO_ENTITY_ID", "pinterest-entity")
    monkeypatch.setenv("COMPOSIO_ACCOUNT_JUST_ONE_API_AMAZON_GET_PRODUCT_DETAIL", "just-one-api-account")

    asyncio.run(
        runtime_hardening._direct_composio_execute(
            "JUST_ONE_API_AMAZON_GET_PRODUCT_DETAIL",
            {"asin": "B092J8LPWR", "country": "US"},
            retries=0,
        )
    )

    payload = FakeClient.captured[-1]["payload"]
    assert payload["connected_account_id"] == "just-one-api-account"
    assert "user_id" not in payload
