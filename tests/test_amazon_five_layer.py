from amazon_five_layer import _affiliate_with_title


def test_just_one_api_affiliate_url_preserves_title_and_exact_asin():
    url = _affiliate_with_title(
        "B092J8LPWR",
        "HANYCONY Surge Protector Power Strip, 1080J, 5 Ft Braided Extension Cord",
    )

    assert "/HANYCONY-Surge-Protector-Power-Strip-1080J-5-Ft-Braided-Extension-Cord/dp/B092J8LPWR" in url
    assert url.endswith("?tag=desiredplus-20")


from amazon_composio_discovery import composio_ready

def test_composio_ready_requires_project_connected_account(monkeypatch):
    monkeypatch.setenv("COMPOSIO_API_KEY", "ak_project_test")
    monkeypatch.setenv("COMPOSIO_ENTITY_ID", "entity-test")
    monkeypatch.delenv("COMPOSIO_JUST_ONE_API_ACCOUNT_ID", raising=False)
    assert composio_ready() is False
    monkeypatch.setenv("COMPOSIO_JUST_ONE_API_ACCOUNT_ID", "just_one_api_connected_account")
    assert composio_ready() is True

