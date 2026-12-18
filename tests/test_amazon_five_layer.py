from amazon_five_layer import _affiliate_with_title


def test_just_one_api_affiliate_url_preserves_title_and_exact_asin():
    url = _affiliate_with_title(
        "B092J8LPWR",
        "HANYCONY Surge Protector Power Strip, 1080J, 5 Ft Braided Extension Cord",
    )

    assert "/HANYCONY-Surge-Protector-Power-Strip-1080J-5-Ft-Braided-Extension-Cord/dp/B092J8LPWR" in url
    assert url.endswith("?tag=desiredplus-20")
