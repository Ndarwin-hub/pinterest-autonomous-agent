import asyncio

import image_quality as iq

ASIN = "B0ABC12345"
PRODUCT = {"asin": ASIN, "url": f"https://www.amazon.com/dp/{ASIN}", "name": "Verified Product Model"}


class NoFallbackAgent:
    async def search_composio_images(self, *args, **kwargs):
        raise AssertionError("Composio search fallback must never be called")


def _patch(monkeypatch, page_images):
    async def no_api(product):
        return []

    async def no_cdn(product):
        return []

    async def page(product):
        return page_images

    async def validate(items):
        return list(items)

    async def deduplicate(items, used_urls):
        return list(items)

    monkeypatch.setattr(iq, "search_amazon_api_images", no_api)
    monkeypatch.setattr(iq, "search_amazon_asin_cdn_images", no_cdn)
    monkeypatch.setattr(iq, "search_amazon_product_images", page)
    monkeypatch.setattr(iq, "validate_many", validate)
    monkeypatch.setattr(iq, "filter_obvious_non_product", lambda items, product: list(items))
    monkeypatch.setattr(iq, "_remove_visual_duplicates", deduplicate)
    monkeypatch.setattr(iq, "score", lambda item, product, strategy: 100)


def test_exact_asin_gallery_is_accepted_and_tagged(monkeypatch):
    _patch(monkeypatch, [{"url": "https://m.media-amazon.com/images/I/exact.jpg", "provider": "amazon_exact_asin_gallery"}])
    result = asyncio.run(iq.choose_candidates(PRODUCT, {"key": "hero"}, 1, set(), NoFallbackAgent()))
    assert len(result) == 1
    assert result[0]["provider"] == "amazon_exact_asin_gallery"
    assert result[0]["asin"] == ASIN
    assert result[0]["source_url"] == f"https://www.amazon.com/dp/{ASIN}"
    assert result[0]["identity_verified"] is True


def test_search_engine_images_are_rejected_and_never_used_as_fallback(monkeypatch):
    _patch(monkeypatch, [{"url": "https://unrelated.example/image.jpg", "provider": "independent_bing_image"}])
    result = asyncio.run(iq.choose_candidates(PRODUCT, {"key": "hero"}, 1, set(), NoFallbackAgent()))
    assert result == []


def test_missing_exact_asin_images_fail_closed(monkeypatch):
    _patch(monkeypatch, [])
    result = asyncio.run(iq.choose_candidates(PRODUCT, {"key": "hero"}, 1, set(), NoFallbackAgent()))
    assert result == []


def test_mismatched_product_url_fails_before_image_search(monkeypatch):
    called = {"value": False}
    async def unexpected(product):
        called["value"] = True
        return []
    monkeypatch.setattr(iq, "search_amazon_api_images", unexpected)
    bad = dict(PRODUCT, url="https://www.amazon.com/dp/B0ZZZ99999")
    result = asyncio.run(iq.choose_candidates(bad, {"key": "hero"}, 1, set(), NoFallbackAgent()))
    assert result == []
    assert called["value"] is False
