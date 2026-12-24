import asyncio
from types import SimpleNamespace

from image_quality import search_just_one_api_images


def test_just_one_api_gallery_requires_exact_asin_and_amazon_gallery_hosts():
    async def fake_run(slug, arguments, retries=0):
        assert slug == "JUST_ONE_API_AMAZON_GET_PRODUCT_DETAIL"
        assert arguments == {"asin": "B092J8LPWR", "country": "US"}
        return {
            "code": 0,
            "data": {
                "asin": "B092J8LPWR",
                "product_url": "https://www.amazon.com/dp/B092J8LPWR",
                "product_photo": "https://m.media-amazon.com/images/I/61q9hmplGFL._AC_UY654_.jpg",
                "product_photos": [
                    "https://m.media-amazon.com/images/I/61q9hmplGFL._AC_UY654_.jpg",
                    "https://images-na.ssl-images-amazon.com/images/I/71FtSiqsK3L.jpg",
                    "https://example.com/not-amazon.jpg",
                ],
                "product_photos_labeled": [{"url": "https://m.media-amazon.com/images/I/71FtSiqsK3L.jpg"}],
            },
        }

    agent = SimpleNamespace(run_composio_tool=fake_run)
    result = asyncio.run(search_just_one_api_images(
        {"asin": "B092J8LPWR", "url": "https://www.amazon.com/dp/B092J8LPWR?tag=desiredplus-20"},
        agent,
    ))

    assert len(result) >= 2
    assert len({x["url"] for x in result}) == len(result)
    assert all(x["provider"] == "just_one_api_amazon_gallery" for x in result)
    assert all(x["asin"] == "B092J8LPWR" for x in result)
    assert all(
        ("m.media-amazon.com/images/I/" in x["url"] or "images-na.ssl-images-amazon.com/images/I/" in x["url"])
        for x in result
    )
    assert all("example.com" not in x["url"] for x in result)


def test_just_one_api_gallery_rejects_asin_mismatch():
    async def fake_run(slug, arguments, retries=0):
        return {"code": 0, "data": {"asin": "B000000000", "product_photos": [
            "https://m.media-amazon.com/images/I/61q9hmplGFL.jpg"
        ]}}

    agent = SimpleNamespace(run_composio_tool=fake_run)
    result = asyncio.run(search_just_one_api_images(
        {"asin": "B092J8LPWR", "url": "https://www.amazon.com/dp/B092J8LPWR?tag=desiredplus-20"},
        agent,
    ))
    assert result == []


def test_amazon_page_title_extractor_uses_product_metadata_when_visible_title_missing():
    from image_quality import _extract_amazon_product_page_title
    html = '''<html><head>
      <meta property="og:title" content="Anker USB C to USB C Cable, 60W Fast Charging Cable">
      <script type="application/ld+json">{"@type":"Product","name":"Anker USB C to USB C Cable, 60W Fast Charging Cable"}</script>
    </head><body><div id="dp-container">Product page</div></body></html>'''
    assert _extract_amazon_product_page_title(html) == "Anker USB C to USB C Cable, 60W Fast Charging Cable"


def test_amazon_page_title_extractor_rejects_generic_interstitial_title():
    from image_quality import _extract_amazon_product_page_title
    html = '<html><head><title>Amazon.com</title><meta property="og:title" content="Amazon.com"></head></html>'
    assert _extract_amazon_product_page_title(html) == ""
