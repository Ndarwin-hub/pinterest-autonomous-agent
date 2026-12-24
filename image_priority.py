"""Image priority supervisor for Pinterest.

Priority contract:
1. Composio Image Search native 8K+ imagery.
2. Composio Image Search native 4K+ imagery.
3. Other executable genuine image providers (for example Pexels or configured
   Pixabay/Unsplash), ranked by verified resolution.
4. Existing executable AI image generation/editing path, when the agent exposes
   one; never claim it is available when it is not.
5. Verified 4K local upscale/derivative of the best genuine external image.
6. Native product-page imagery, only when priorities 1-5 cannot satisfy the
   resolution requirements.
7. No placeholder fallback; fail closed.

Composio Image Search is called directly from Railway using the configured
Composio project key, so the first two priorities do not depend on a separate
per-provider entity connection. Image dimensions are always verified by
actually fetching the image; URL metadata alone is never trusted.
"""
from __future__ import annotations

import base64
import io
import os
from typing import Any, Dict, List, Set

from image_fingerprint import attach_fingerprint, diversity_bonus, is_near_duplicate, known_fingerprints, similarity

import httpx

TARGET_W, TARGET_H = 2160, 3840
NATIVE_8K_MIN = 6000
NATIVE_4K_MIN = 3500
MAX_DOWNLOAD = 18 * 1024 * 1024
COMPOSIO_API_KEY = os.getenv("COMPOSIO_API_KEY", "").strip()
COMPOSIO_ENTITY_ID = os.getenv("COMPOSIO_ENTITY_ID", "default").strip() or "default"


def _pixels(c: Dict[str, Any]) -> int:
    return int(c.get("width") or 0) * int(c.get("height") or 0)


def _native_tier(c: Dict[str, Any]) -> int:
    m = max(int(c.get("width") or 0), int(c.get("height") or 0))
    if m >= NATIVE_8K_MIN:
        return 4
    if m >= NATIVE_4K_MIN:
        return 3
    if m >= 2000:
        return 2
    if m >= 1000:
        return 1
    return 0


def _provider_rank(provider: str) -> int:
    # Priority is encoded by stage in get_best_pin_image; this is only a
    # deterministic tie-break inside a stage.
    return {
        "composio_search_image": 5,
        "pexels": 4,
        "pixabay": 3,
        "unsplash": 3,
        "product_page": 1,
    }.get(provider or "", 0)


async def _probe_dimensions(url: str) -> tuple[int, int, bytes | None]:
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code >= 400 or not r.content or len(r.content) > MAX_DOWNLOAD:
                return 0, 0, None
            from PIL import Image
            data = r.content
            with Image.open(io.BytesIO(data)) as im:
                return int(im.width), int(im.height), data
    except Exception:
        return 0, 0, None


async def _composio_image_search(query: str, num: int = 20) -> List[Dict[str, Any]]:
    """Execute Composio's auth-free Google Images-backed image search."""
    if not COMPOSIO_API_KEY:
        return []
    endpoint = "https://backend.composio.dev/api/v3.1/tools/execute/COMPOSIO_SEARCH_IMAGE"
    payload = {
        "user_id": COMPOSIO_ENTITY_ID,
        "arguments": {"query": query, "num": min(max(int(num), 1), 100)},
        "version": "latest",
        "dangerously_skip_version_check": True,
    }
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(
                endpoint,
                headers={"x-api-key": COMPOSIO_API_KEY, "Content-Type": "application/json"},
                json=payload,
            )
            if r.status_code >= 400:
                return []
            data = r.json() or {}
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                data = data["data"]
            rows = data.get("images_results") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                return []
            out: List[Dict[str, Any]] = []
            for x in rows:
                if not isinstance(x, dict):
                    continue
                url = x.get("original") or x.get("original_url") or x.get("link")
                if not url or not str(url).startswith("http"):
                    continue
                out.append({
                    "url": str(url),
                    "provider": "composio_search_image",
                    "id": str(x.get("position") or x.get("thumbnail") or ""),
                    "source": x.get("source") or x.get("title"),
                    "license": x.get("license") or "verify_before_commercial_use",
                })
            return out
    except Exception:
        return []


async def _configured_stock(query: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    keys = [("PIXABAY_API_KEY", "pixabay"), ("UNSPLASH_ACCESS_KEY", "unsplash")]
    async with httpx.AsyncClient(timeout=20.0) as client:
        for env, provider in keys:
            key = os.getenv(env, "").strip()
            if not key:
                continue
            try:
                if provider == "pixabay":
                    r = await client.get(
                        "https://pixabay.com/api/",
                        params={"key": key, "q": query, "image_type": "photo", "orientation": "vertical", "per_page": 12},
                    )
                    rows = (r.json() or {}).get("hits", []) if r.status_code < 400 else []
                    for x in rows:
                        out.append({"url": x.get("largeImageURL") or x.get("webformatURL"), "provider": provider, "id": str(x.get("id") or ""), "license": "Pixabay License"})
                else:
                    r = await client.get(
                        "https://api.unsplash.com/search/photos",
                        params={"client_id": key, "query": query, "orientation": "portrait", "per_page": 12},
                    )
                    rows = (r.json() or {}).get("results", []) if r.status_code < 400 else []
                    for x in rows:
                        u = (x.get("urls") or {}).get("full") or (x.get("urls") or {}).get("raw")
                        out.append({"url": u, "provider": provider, "id": str(x.get("id") or ""), "license": "Unsplash License"})
            except Exception:
                continue
    return [x for x in out if x.get("url")]


async def _verify_candidates(candidates: List[Dict[str, Any]], used_urls: Set[str]) -> List[Dict[str, Any]]:
    verified: List[Dict[str, Any]] = []
    seen = set(used_urls)
    for c in candidates:
        url = c.get("url")
        if not url or url in seen:
            continue
        w, h, data = await _probe_dimensions(url)
        if not w or not h:
            continue
        item = dict(c)
        item["width"], item["height"], item["_data"] = w, h, data
        item = attach_fingerprint(item, data)
        verified.append(item)
        seen.add(url)
    return verified


def _best(items: List[Dict[str, Any]], minimum_tier: int = 0, previous: List[Dict[str, Any]] | None = None) -> Dict[str, Any] | None:
    eligible = [x for x in items if _native_tier(x) >= minimum_tier]
    if not eligible:
        return None
    previous = previous or []
    # Hard rule: never reuse a near-duplicate just because it has better resolution.
    # If this source has no visually fresh candidate, return None so another
    # source/query can be searched instead of publishing the same-looking image.
    fresh = [x for x in eligible if not is_near_duplicate(x, previous)]
    if not fresh:
        return None
    return max(fresh, key=lambda x: (diversity_bonus(x, previous), _native_tier(x), _pixels(x), _provider_rank(x.get("provider", ""))))


def _to_4k(data: bytes) -> str | None:
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        scale = min(TARGET_W / im.width, TARGET_H / im.height)
        nw = max(1, int(im.width * scale))
        nh = max(1, int(im.height * scale))
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (TARGET_W, TARGET_H), (255, 255, 255))
        canvas.paste(im, ((TARGET_W - nw) // 2, (TARGET_H - nh) // 2))
        out = io.BytesIO()
        canvas.save(out, format="JPEG", quality=96, subsampling=0, optimize=True)
        return base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        return None


async def _try_existing_ai(agent: Any, product: Dict[str, Any], strategy: Dict[str, Any]) -> Dict[str, Any] | None:
    """Use an existing executable AI image hook only when the agent exposes one."""
    for name in ("generate_pin_image", "generate_ai_image", "openai_generate_image"):
        fn = getattr(agent, name, None)
        if not callable(fn):
            continue
        try:
            result = await fn(product, strategy)
            if isinstance(result, dict) and result.get("value"):
                return result
        except Exception:
            continue
    return None


async def get_best_pin_image(product: Dict[str, Any], strategy: Dict[str, Any], pin_index: int, job_store: Any, job_id: str, used_urls: Set[str], agent: Any) -> Dict[str, Any]:
    """Select only gallery images from this exact Amazon ASIN's product page.

    Search-engine images, stock photos, AI images and generic fallbacks are
    intentionally excluded: visual relevance must never be guessed.
    """
    import re
    from amazon_url import extract_asin_from_url, is_amazon_us_product_url, canonicalize_amazon_product_url
    from image_quality import search_amazon_product_images

    asin = str(product.get("asin") or "").strip().upper()
    source_url = str(product.get("url") or product.get("affiliate_url") or "").strip()
    url_asin = extract_asin_from_url(source_url)
    if not asin or not re.fullmatch(r"[A-Z0-9]{10}", asin):
        raise RuntimeError("PRODUCT_IDENTITY_BLOCKED: missing valid 10-character Amazon ASIN.")
    if not is_amazon_us_product_url(source_url) or url_asin != asin:
        raise RuntimeError(f"PRODUCT_DESTINATION_IDENTITY_MISMATCH: product ASIN={asin}, URL ASIN={url_asin or 'missing'}.")

    canonical = canonicalize_amazon_product_url(source_url, tag="desiredplus-20")
    locked_product = dict(product)
    locked_product["url"] = canonical
    locked_product["affiliate_url"] = canonical

    # Independently verify the product title displayed by the exact ASIN page.
    # This check also protects Kaggle's notebook-level gallery override.
    try:
        import httpx
        from image_quality import _extract_amazon_product_page_title
        async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 Chrome/140 Mobile Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}) as client:
            page = await client.get(f"https://www.amazon.com/dp/{asin}")
        if page.status_code >= 400 or asin not in page.text.upper():
            raise RuntimeError(f"Amazon exact-ASIN page unavailable (HTTP {page.status_code}).")
        # Reuse the shared parser: Amazon mobile/interstitial variants often omit
        # #productTitle while exposing the same product identity in metadata/JSON-LD.
        verified_title = " ".join(_extract_amazon_product_page_title(page.text).split())
        expected_title = " ".join(str(product.get("name") or product.get("title") or "").split())
        stop = {"the", "and", "for", "with", "from", "this", "that", "new", "best", "amazon", "product", "pack", "inch", "in", "of", "to", "a", "an"}
        def title_tokens(value):
            return {t for t in re.findall(r"[a-z0-9]+", value.lower()) if len(t) > 2 and t not in stop}
        expected_tokens = title_tokens(expected_title)
        actual_tokens = title_tokens(verified_title)
        title_overlap = len(expected_tokens & actual_tokens) / max(1, min(len(expected_tokens), len(actual_tokens)))
        if not verified_title or len(expected_tokens) < 2 or title_overlap < 0.60:
            raise RuntimeError(f"Amazon title does not match discovered product (expected={expected_title[:100]!r}, actual={verified_title[:100]!r}, overlap={title_overlap:.2f}).")
        locked_product["verified_amazon_title"] = verified_title
    except Exception as exc:
        raise RuntimeError(f"PRODUCT_TITLE_ASIN_MISMATCH: refusing to publish ASIN {asin}: {exc}") from exc

    job_store.update(job_id, progress=f"Pin {pin_index}: retrieving exact-ASIN Amazon gallery images")
    candidates = await search_amazon_product_images(locked_product)
    exact = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or not candidate.get("url"):
            continue
        item = dict(candidate)
        item["asin"] = asin
        item["source_url"] = f"https://www.amazon.com/dp/{asin}"
        item["identity_evidence"] = f"Exact Amazon product page ASIN {asin}; verified title: {locked_product.get('verified_amazon_title') or ''}"
        item["provider"] = "amazon_exact_asin_gallery"
        exact.append(item)

    verified = await _verify_candidates(exact, used_urls)
    verified = [x for x in verified if str(x.get("asin") or "").upper() == asin and str(x.get("source_url") or "").endswith(f"/dp/{asin}")]
    history = getattr(agent, "_pin_image_fingerprints", None)
    if history is None:
        history = {}
        setattr(agent, "_pin_image_fingerprints", history)
    previous = history.setdefault(job_id, [])
    best = _best(verified, 0, previous)
    if not best:
        raise RuntimeError(f"EXACT_PRODUCT_IMAGE_BLOCKED: no unused, validated image from Amazon ASIN {asin}; product was not published.")

    used_urls.add(best["url"])
    if best.get("_fingerprint"):
        previous.append(best["_fingerprint"])
    return {
        "mode": "url",
        "value": best["url"],
        "provider": "amazon_exact_asin_gallery",
        "id": asin,
        "asin": asin,
        "score": 100,
        "identity_verified": True,
        "license": "Amazon product-page gallery; exact ASIN and page title verified",
        "resolution_tier": "validated_amazon_gallery",
    }


def install(agent: Any) -> None:
    if getattr(agent, "_image_priority_installed", False):
        return
    original = agent.get_best_pin_image

    async def wrapped(product: Dict[str, Any], strategy: Dict[str, Any], pin_index: int, job_store: Any, job_id: str, used_urls: Set[str]):
        try:
            return await get_best_pin_image(product, strategy, pin_index, job_store, job_id, used_urls, agent)
        except Exception as exc:
            # Never silently bypass the diversity selector with the legacy selector.
            job_store.update(job_id, progress=f"Pin {pin_index}: exact-ASIN image selector error: {type(exc).__name__}")
            raise

    agent.get_best_pin_image = wrapped
    agent._image_priority_installed = True
