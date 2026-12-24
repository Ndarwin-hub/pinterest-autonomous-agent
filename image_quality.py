"""Fail-closed visual image validation and selection shared by every publication path."""
from __future__ import annotations
import asyncio, io, logging, os, re, math, hashlib, json, base64
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple
import httpx
from PIL import Image, ImageFile
from advanced_image_intelligence import filter_obvious_non_product, advanced_tiebreak_key
logger=logging.getLogger("pinterest-agent.image-quality")
MIN_DIMENSION=450
PREFERRED_MIN_DIMENSION=1200
PREFERRED_PORTRAIT_MIN_HEIGHT=1200
MAX_ASPECT=2.0
MIN_SCORE=85
MAX_CANDIDATES_PER_PIN=12
MAX_IMAGE_BYTES_TO_INSPECT=12*1024*1024
MIN_IMAGE_BYTES_TO_INSPECT=512
# Guard decoded pixel buffers as well as compressed download size.
def _bounded_int_env(name: str, default: int, minimum: int, maximum: Optional[int] = None) -> int:
    """Parse tunables defensively so a bad optional env value cannot crash startup."""
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Invalid %s; using safe default %s", name, default)
        value = default
    value = max(minimum, value)
    return min(maximum, value) if maximum is not None else value

MAX_IMAGE_PIXELS_TO_INSPECT=_bounded_int_env("IMAGE_QUALITY_MAX_PIXELS", 24000000, 1)
# Keep validated source bytes only in a small process-local LRU cache.
VALIDATED_CACHE_MAX_BYTES=_bounded_int_env("VALIDATED_IMAGE_CACHE_MAX_BYTES", 32*1024*1024, 0)
VALIDATION_CONCURRENCY=_bounded_int_env("IMAGE_VALIDATION_CONCURRENCY", 3, 1, 6)
BLANK_STDDEV_THRESHOLD=4.0
BLANK_UNIQUE_COLOR_THRESHOLD=24
VISUAL_DUPLICATE_THRESHOLD=0.01
PEXELS_API_KEY=os.getenv("PEXELS_API_KEY","").strip()
COMPOSIO_API_KEY=os.getenv("COMPOSIO_API_KEY","").strip()
_VALIDATED_URL_CACHE=OrderedDict()
_VALIDATED_URL_CACHE_BYTES=0

def _cache_validated_bytes(url: str, raw: bytes) -> None:
    """Retain validated image bytes under a strict process-wide byte budget."""
    global _VALIDATED_URL_CACHE_BYTES
    previous = _VALIDATED_URL_CACHE.pop(url, None)
    if previous is not None:
        _VALIDATED_URL_CACHE_BYTES -= len(previous)
    if VALIDATED_CACHE_MAX_BYTES <= 0 or len(raw) > VALIDATED_CACHE_MAX_BYTES:
        return
    _VALIDATED_URL_CACHE[url] = raw
    _VALIDATED_URL_CACHE_BYTES += len(raw)
    while _VALIDATED_URL_CACHE and _VALIDATED_URL_CACHE_BYTES > VALIDATED_CACHE_MAX_BYTES:
        _, evicted = _VALIDATED_URL_CACHE.popitem(last=False)
        _VALIDATED_URL_CACHE_BYTES -= len(evicted)

def _get_cached_validated_bytes(url: str) -> Optional[bytes]:
    raw = _VALIDATED_URL_CACHE.pop(url, None)
    if raw is not None:
        _VALIDATED_URL_CACHE[url] = raw
    return raw


def inspect_image_bytes(raw: bytes, debug_url: str = "") -> Optional[Dict[str,Any]]:
    """Hard technical image-integrity validation; aesthetic quality remains separate."""
    if not raw or len(raw) < MIN_IMAGE_BYTES_TO_INSPECT or len(raw) > MAX_IMAGE_BYTES_TO_INSPECT:
        if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=empty_too_small_or_too_large bytes=%s", debug_url, len(raw or b""))
        return None
    try:
        im=Image.open(io.BytesIO(raw))
        width, height = int(im.width), int(im.height)
        if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS_TO_INSPECT:
            if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=pixel_limit:%sx%s max_pixels=%s", debug_url, width, height, MAX_IMAGE_PIXELS_TO_INSPECT)
            im.close()
            return None
        im.verify()
        im=Image.open(io.BytesIO(raw))
        width, height = int(im.width), int(im.height)
        if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS_TO_INSPECT:
            if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=pixel_limit:%sx%s max_pixels=%s", debug_url, width, height, MAX_IMAGE_PIXELS_TO_INSPECT)
            im.close()
            return None
        if width < MIN_DIMENSION or height < MIN_DIMENSION:
            if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=too_small:%sx%s", debug_url, im.width, im.height)
            return None
        im.load()
        ratio=max(im.width,im.height)/max(1,min(im.width,im.height))
        if ratio > MAX_ASPECT:
            if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=bad_aspect:%sx%s", debug_url, im.width, im.height)
            return None
        rgba=im.convert("RGBA"); alpha=list(rgba.getchannel("A").resize((64,64)).getdata())
        opaque_ratio=sum(1 for a in alpha if a>=250)/len(alpha)
        if opaque_ratio < 0.20:
            if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=transparent:%.3f", debug_url, opaque_ratio)
            return None
        rgb=rgba.convert("RGB").resize((64,64),Image.Resampling.LANCZOS); px=list(rgb.getdata())
        gray=[0.299*r+0.587*g+0.114*b for r,g,b in px]; mean=sum(gray)/len(gray)
        std=math.sqrt(sum((v-mean)**2 for v in gray)/len(gray)); unique=len(set(px))
        hist=[0]*32
        for v in gray: hist[min(31,int(v//8))]+=1
        entropy=-sum((n/len(gray))*math.log2(n/len(gray)) for n in hist if n)
        if std < BLANK_STDDEV_THRESHOLD or unique < BLANK_UNIQUE_COLOR_THRESHOLD or entropy < 1.8:
            if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=blank_like std=%.3f unique=%s entropy=%.3f", debug_url, std, unique, entropy)
            return None
        from PIL import ImageFilter
        edge_px=list(rgb.convert("L").filter(ImageFilter.FIND_EDGES).getdata())
        edge_ratio=sum(1 for v in edge_px if v>=180)/len(edge_px)
        sat=sum(max(p)-min(p) for p in px)/len(px)
        if edge_ratio > 0.34 and sat < 18 and entropy < 5.0:
            if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=edge_heavy edge=%.3f sat=%.2f entropy=%.3f", debug_url, edge_ratio, sat, entropy)
            return None
        from image_fingerprint import fingerprint
        return {"width":int(im.width),"height":int(im.height),"sha256":hashlib.sha256(raw).hexdigest(),
                "stddev":round(std,3),"unique_colors":unique,"entropy":round(entropy,3),
                "opaque_ratio":round(opaque_ratio,4),"edge_ratio":round(edge_ratio,4),
                "quality_advisory":{"too_small":False,"bad_aspect":False,"blank_like":False,"transparent":False,"edge_heavy":False},
                "_fingerprint":fingerprint(raw)}
    except Exception as exc:
        if debug_url: logger.info("IMAGE_REJECT provider_url=%s reason=decode:%s", debug_url, type(exc).__name__)
        return None


async def _fetch_image_bytes(url:str)->Optional[bytes]:
    if not url or not str(url).startswith(("http://","https://")): return None
    try:
        chunks=[]; total=0
        async with httpx.AsyncClient(timeout=25,follow_redirects=True) as client:
            async with client.stream("GET",url,headers={"User-Agent":"Mozilla/5.0 PinterestAgent/quality"}) as r:
                ct=(r.headers.get("content-type") or "").lower()
                declared_size=r.headers.get("content-length")
                if r.status_code>=400:
                    logger.debug("image fetch rejected url=%s status=%s", url, r.status_code)
                    return None
                if ct and not ct.startswith("image/"):
                    logger.debug("image fetch rejected url=%s content_type=%s", url, ct)
                    return None
                if declared_size:
                    try:
                        if int(declared_size) > MAX_IMAGE_BYTES_TO_INSPECT:
                            logger.debug("image fetch rejected url=%s declared_bytes=%s max=%s", url, declared_size, MAX_IMAGE_BYTES_TO_INSPECT)
                            return None
                    except ValueError:
                        pass
                async for chunk in r.aiter_bytes(64*1024):
                    total += len(chunk)
                    if total > MAX_IMAGE_BYTES_TO_INSPECT:
                        logger.debug("image fetch rejected url=%s bytes_over_limit max=%s", url, MAX_IMAGE_BYTES_TO_INSPECT)
                        return None
                    chunks.append(chunk)
        if total < MIN_IMAGE_BYTES_TO_INSPECT:
            logger.debug("image fetch rejected url=%s bytes=%s min=%s", url, total, MIN_IMAGE_BYTES_TO_INSPECT)
            return None
        return b"".join(chunks)
    except Exception as exc:
        logger.debug("image fetch exception url=%s error=%s", url, str(exc)[:180])
        return None

async def inspect_image_url(url:str)->Optional[Tuple[int,int]]:
    if not url or not str(url).startswith(("http://","https://")): return None
    parser=ImageFile.Parser(); total=0
    try:
        async with httpx.AsyncClient(timeout=18,follow_redirects=True) as client:
            async with client.stream("GET",url,headers={"User-Agent":"Mozilla/5.0 PinterestAgent/quality"}) as r:
                if r.status_code>=400:return None
                ct=(r.headers.get("content-type") or "").lower()
                if ct and "image" not in ct:return None
                async for chunk in r.aiter_bytes(16384):
                    total+=len(chunk)
                    if total>MAX_IMAGE_BYTES_TO_INSPECT:break
                    parser.feed(chunk)
                    if parser.image is not None:return int(parser.image.width),int(parser.image.height)
    except Exception:pass
    return None
def hard_gate(w:int,h:int)->Tuple[bool,str]:
    if w <= 0 or h <= 0 or w*h > MAX_IMAGE_PIXELS_TO_INSPECT:return False,f"pixel_limit:{w}x{h}"
    if min(w,h)<MIN_DIMENSION:return False,f"too_small:{w}x{h}"
    ratio=max(w,h)/max(1,min(w,h))
    if ratio>MAX_ASPECT:return False,f"bad_aspect:{w}x{h}"
    return True,"ok"
async def inspect_image_content(url:str)->Optional[Dict[str,Any]]:
    raw=await _fetch_image_bytes(url)
    return inspect_image_bytes(raw, url) if raw else None

async def validate(c:Dict[str,Any])->Optional[Dict[str,Any]]:
    url=str(c.get("url") or "")
    raw=await _fetch_image_bytes(url)
    content=inspect_image_bytes(raw,url) if raw else None
    if not content:
        logger.info("IMAGE_REJECT provider=%s reason=content_validation_failed url=%s",c.get("provider"),url[:220])
        return None
    _cache_validated_bytes(url, raw)
    x=dict(c); x.update(content)
    x.update(quality_gate="hard_integrity_passed",content_gate="passed",content_sha256=content["sha256"],content_entropy=content["entropy"])
    return x

async def materialize_validated_url(url:str,path:str)->bool:
    """Write the exact bytes already accepted by validation, avoiding a second CDN fetch."""
    raw=_get_cached_validated_bytes(url)
    if raw is None:
        raw=await _fetch_image_bytes(url)
    if not raw or not inspect_image_bytes(raw,url):
        return False
    try:
        with open(path,"wb") as f: f.write(raw)
        return True
    except Exception:
        return False


async def validate_many(raw:List[Dict[str,Any]])->List[Dict[str,Any]]:
    seen=set();unique=[]
    for c in raw:
        u=c.get("url")
        if u and u not in seen:
            seen.add(u);unique.append(c)
    # Bound both network transfers and Pillow decoding. A semaphore prevents a
    # large candidate list from creating dozens of simultaneous image buffers.
    semaphore=asyncio.Semaphore(VALIDATION_CONCURRENCY)
    async def bounded_validate(candidate):
        async with semaphore:
            try:
                return await validate(candidate)
            except Exception as exc:
                logger.warning("IMAGE_REJECT provider=%s reason=validation_exception:%s", candidate.get("provider"), type(exc).__name__)
                return None
    checked=await asyncio.gather(*(bounded_validate(c) for c in unique[:60]))
    accepted=[c for c in checked if c]
    logger.info("image validation batch candidates=%d unique=%d accepted=%d concurrency=%d cache_bytes=%d cache_entries=%d",
                len(raw), len(unique), len(accepted), VALIDATION_CONCURRENCY,
                _VALIDATED_URL_CACHE_BYTES, len(_VALIDATED_URL_CACHE))
    return accepted
def score(c:Dict[str,Any],product:Dict[str,Any],strategy:str)->int:
    p=(c.get("provider") or "").lower();src=(c.get("source") or "").lower();name=(product.get("name") or "").lower();brand=(product.get("brand") or "").lower();w,h=int(c.get("width") or 0),int(c.get("height") or 0);ratio=w/max(1,h);s=45
    if p=="product_page":s+=30
    if w>=3840 or h>=3840:s+=20
    elif w>=2160 or h>=2160:s+=15
    elif w>=1440 or h>=1440:s+=10
    elif w>=1200 or h>=1200:s+=6
    elif p=="composio_search_image":
        s+=20
        if brand and brand in src:s+=12
        toks=[x for x in re.findall(r"[a-z0-9]+",name) if len(x)>3];s+=min(10,sum(1 for x in toks[:5] if x in src))
    elif p=="pexels":s+=8
    if min(w,h)>=PREFERRED_MIN_DIMENSION:s+=12
    if .60<=ratio<=.80:s+=14
    elif .80<ratio<=1.05:s+=10
    elif 1.05<ratio<=1.35:s+=7
    elif 1.35<ratio<=1.80:s+=3
    if c.get("original"):s+=2
    return min(100,s)


async def _visual_signature(url:str)->Optional[Tuple[Tuple[int,...],Tuple[int,...]]]:
    """Create a lightweight visual fingerprint for human-visible near-duplicate detection."""
    if not url or not str(url).startswith(("http://","https://")): return None
    try:
        async with httpx.AsyncClient(timeout=12,follow_redirects=True) as client:
            r=await client.get(url,headers={"User-Agent":"Mozilla/5.0 PinterestAgent/visual"})
            if r.status_code>=400 or len(r.content)>1024*1024:return None
        im=Image.open(io.BytesIO(r.content))
        if im.width <= 0 or im.height <= 0 or im.width*im.height > MAX_IMAGE_PIXELS_TO_INSPECT:
            im.close()
            return None
        im.load()
        im=im.convert("RGB").resize((32,32))
        px=list(im.getdata())
        gray=[(299*r+587*g+114*b)//1000 for r,g,b in px]
        avg=sum(gray)/len(gray)
        ah=tuple(1 if v>=avg else 0 for v in gray)
        hist=[0]*64
        for r,g,b in px:
            hist=((r//64)*16)+((g//64)*4)+(b//64),
            hist_index=hist[0]
            # histogram bucket update kept explicit for portability
            if not hasattr(_visual_signature,"_dummy"): pass
        hist=[0]*64
        for r,g,b in px: hist[((r//64)*16)+((g//64)*4)+(b//64)]+=1
        total=float(len(px)); hist=tuple(round(v/total,5) for v in hist)
        return ah,hist
    except Exception:return None

def _visual_distance(a,b)->float:
    if not a or not b:return 1.0
    ah1,h1=a; ah2,h2=b
    hamming=sum(x!=y for x,y in zip(ah1,ah2))/max(1,len(ah1))
    color=sum(abs(x-y) for x,y in zip(h1,h2))/max(1,len(h1))
    return 0.75*hamming+0.25*min(1.0,color*4.0)

async def _remove_visual_duplicates(candidates:List[Dict[str,Any]],used_urls:set)->List[Dict[str,Any]]:
    """Prefer visually distinct images, but never block a product when only URL-distinct usable images remain."""
    if not candidates: return []
    used_sigs=[]
    for u in list(used_urls)[:4]:
        sig=await _visual_signature(u)
        if sig: used_sigs.append(sig)
    selected=[]; selected_sigs=[]; deferred=[]
    for c in candidates:
        u=c.get("url")
        if not u or u in used_urls: continue
        if c.get("provider")=="pillow_card": continue
        sig=await _visual_signature(u)
        if sig is None:
            selected.append(c)
            if len(selected)>=MAX_CANDIDATES_PER_PIN: break
            continue
        distances=[_visual_distance(sig,x) for x in used_sigs+selected_sigs]
        c["visual_distance"]=round(min(distances),4) if distances else 1.0
        if distances and min(distances)<VISUAL_DUPLICATE_THRESHOLD:
            deferred.append(c)
            continue
        selected.append(c); selected_sigs.append(sig)
        if len(selected)>=MAX_CANDIDATES_PER_PIN: break
    if len(selected)<MAX_CANDIDATES_PER_PIN:
        for c in deferred:
            if c not in selected:
                c["duplicate_advisory"]=True
                selected.append(c)
                if len(selected)>=MAX_CANDIDATES_PER_PIN: break
    return selected


async def search_pexels(query:str,agent_mod:Any)->List[Dict[str,Any]]:
    if PEXELS_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                r=await client.get("https://api.pexels.com/v1/search",headers={"Authorization":PEXELS_API_KEY},params={"query":query[:90],"orientation":"portrait","per_page":12})
                if r.status_code<400:
                    out=[]
                    for p in (r.json().get("photos") or []):
                        src=p.get("src") or {};u=src.get("original") or src.get("large2x") or src.get("large")
                        if u:out.append({"url":u,"provider":"pexels","id":str(p.get("id") or ""),"source":"pexels","license":"Pexels License","original":True})
                    return out
        except Exception:pass
    try:
        data=await agent_mod.run_composio_tool("PEXELS_SEARCH_PHOTOS",{"query":query[:80],"orientation":"portrait","per_page":10},retries=0)
        out=[]
        for p in (data.get("photos") or []):
            src=p.get("src") or {};u=src.get("large2x") or src.get("large") or src.get("original") or src.get("portrait")
            if u:out.append({"url":u,"provider":"pexels","id":str(p.get("id") or ""),"source":"pexels","license":"Pexels License","original":True})
        return out
    except Exception:return []
async def search_independent_bing_images(query:str,num:int=12)->List[Dict[str,Any]]:
    """Independent web-image fallback that does not depend on Composio."""
    try:
        endpoint="https://www.bing.com/images/search"
        headers={"User-Agent":os.getenv("PIN_N_SEARCH_USER_AGENT","Mozilla/5.0"),"Accept":"text/html,application/xhtml+xml","Accept-Language":"en-US,en;q=0.9"}
        async with httpx.AsyncClient(timeout=20,follow_redirects=True,headers=headers) as client:
            r=await client.get(endpoint,params={"q":query[:120],"form":"HDRSC2"})
            r.raise_for_status()
        out=[]
        # Bing has changed its image-result markup over time. Parse the embedded
        # murl metadata directly instead of relying on the old iisc anchor class.
        for m in re.finditer(r'\bm=["\']([^"\']+)["\']',r.text,re.I):
            try:
                raw=m.group(1).replace("&quot;","\"").replace("&#34;","\"").replace("\\\"","\"")
                meta=json.loads(raw)
            except Exception:
                continue
            u=str(meta.get("murl") or "")
            if not u.startswith(("http://","https://")): continue
            evidence=" ".join(str(meta.get(k) or "") for k in ("purl","title","desc","turl","source"))
            out.append({"url":u,"provider":"independent_bing_image","id":str(meta.get("purl") or ""),"source":str(meta.get("purl") or ""),"identity_evidence":evidence,"thumbnail_url":str(meta.get("turl") or ""),"license":"web_search_verify_usage"})
            if len(out)>=num: break
        logger.info("Independent Bing image search query=%s results=%s",query,len(out))
        return out
    except Exception as exc:
        logger.warning("Independent Bing image search failed query=%s: %s",query,str(exc)[:300])
        return []

async def search_amazon_asin_cdn_images(product:Dict[str,Any])->List[Dict[str,Any]]:
    """Construct exact Amazon CDN gallery candidates from the verified ASIN."""
    url=str(product.get("url") or "")
    asin=str(product.get("asin") or "").upper().strip()
    if not asin:
        m=re.search(r"(?:/dp/|/gp/product/)([A-Z0-9]{10})",url,re.I)
        asin=m.group(1).upper() if m else ""
    if not asin: return []
    out=[]
    for shot in range(1,10):
        n=f"{shot:02d}"
        for host in ("https://images-na.ssl-images-amazon.com/images/P","https://m.media-amazon.com/images/P"):
            for suffix in (".LZZZZZZZ.jpg",".jpg","._SL1500_.jpg"):
                u=f"{host}/{asin}.{n}{suffix}"
                if u not in [x["url"] for x in out]:
                    out.append({"url":u,"provider":"amazon_asin_cdn","source":"Amazon ASIN CDN gallery","license":"Amazon product listing","original":True})
    logger.info("Amazon ASIN CDN gallery asin=%s candidates=%s",asin,len(out))
    return out

async def search_amazon_api_images(product:Dict[str,Any])->List[Dict[str,Any]]:
    """Use Amazon Creators API primary + variant large images when credentials are available."""
    try:
        from amazon_client import AmazonCreatorsClient, amazon_credentials_present, extract_asin_from_item
        if not amazon_credentials_present():
            return []
        url=str(product.get("url") or "")
        asin=str(product.get("asin") or "").upper().strip()
        if not asin:
            m=re.search(r"(?:/dp/|/gp/product/)([A-Z0-9]{10})",url,re.I)
            asin=m.group(1).upper() if m else ""
        if not asin:
            return []
        client=AmazonCreatorsClient()
        items=await client.get_items([asin])
        out=[]
        def walk(node):
            if isinstance(node,dict):
                for k,v in node.items():
                    if k.lower()=="url" and isinstance(v,str) and "m.media-amazon.com/images/I/" in v.lower():
                        low=v.lower()
                        if not any(x in low for x in ("amazon_logo","amazon-logo","social_share","prime_logo","prime-logo")):
                            if v not in [x["url"] for x in out]:
                                out.append({"url":v,"provider":"amazon_creators_api","source":"Amazon Creators API images","license":"Amazon product listing","original":True})
                    else: walk(v)
            elif isinstance(node,list):
                for v in node: walk(v)
        for item in items:
            item_asin=extract_asin_from_item(item) if isinstance(item,dict) else None
            if not item_asin or item_asin!=asin: continue
            walk(item.get("images") if isinstance(item,dict) else {})
        logger.info("Amazon Creators API gallery asin=%s candidates=%s",asin,len(out))
        return out[:24]
    except Exception as exc:
        logger.info("Amazon Creators API image tier unavailable: %s",str(exc)[:220])
        return []

async def search_just_one_api_images(product:Dict[str,Any],agent_mod:Any)->List[Dict[str,Any]]:
    """Retrieve Amazon gallery images through the connected catalog API, bound to the exact ASIN."""
    asin=str(product.get("asin") or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{10}",asin):
        return []
    try:
        result=await agent_mod.run_composio_tool(
            "JUST_ONE_API_AMAZON_GET_PRODUCT_DETAIL",
            {"asin":asin,"country":"US"},
            retries=0,
        )
        if not isinstance(result,dict):
            return []
        if isinstance(result.get("data"),dict):
            result=result["data"]
        if result.get("code") not in (None,0,"0"):
            logger.warning("Just One API product detail returned code=%s asin=%s",result.get("code"),asin)
            return []
        detail=result.get("data") if isinstance(result.get("data"),dict) else result
        returned_asin=str(detail.get("asin") or "").strip().upper()
        if returned_asin!=asin:
            logger.error("JUST_ONE_API_ASIN_MISMATCH requested=%s returned=%s",asin,returned_asin)
            return []
        from amazon_url import extract_asin_from_url
        product_url=str(detail.get("product_url") or "")
        if product_url and extract_asin_from_url(product_url)!=asin:
            logger.error("JUST_ONE_API_PRODUCT_URL_MISMATCH asin=%s url=%s",asin,product_url[:180])
            return []
        raw=[]
        for item in detail.get("product_photos_labeled") or []:
            if isinstance(item,dict): raw.append(item.get("url"))
        raw.extend(detail.get("product_photos") or [])
        raw.append(detail.get("product_photo"))
        out=[]; seen=set()
        for value in raw:
            url=str(value or "").strip()
            if not url.startswith(("https://","http://")) or url in seen:
                continue
            from urllib.parse import urlparse
            parsed=urlparse(url)
            host=(parsed.hostname or "").lower()
            if host not in {"m.media-amazon.com","images-na.ssl-images-amazon.com"}:
                continue
            if "/images/i/" not in parsed.path.lower():
                continue
            low=url.lower()
            if any(x in low for x in ("amazon_logo","amazon-logo","social_share","prime_logo","prime-logo")):
                continue
            seen.add(url)
            out.append({
                "url":url,
                "provider":"just_one_api_amazon_gallery",
                "source":product_url or f"https://www.amazon.com/dp/{asin}",
                "source_url":product_url or f"https://www.amazon.com/dp/{asin}",
                "asin":asin,
                "identity_evidence":f"Just One API Amazon US product detail returned exact ASIN {asin}",
                "license":"Amazon product listing gallery",
                "original":True,
            })
        logger.info("Just One API exact-ASIN gallery asin=%s images=%s",asin,len(out))
        return out[:24]
    except Exception as exc:
        logger.warning("Just One API exact-ASIN gallery unavailable asin=%s: %s",asin,str(exc)[:220])
        return []




def _extract_amazon_product_page_title(html: str) -> str:
    """Extract a real product title across Amazon desktop/mobile page variants.

    Amazon sometimes omits #productTitle while still returning product metadata.
    Metadata is accepted only as a title candidate; the caller still checks the
    exact ASIN in the page and enforces token overlap against the discovered title.
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    candidates = []
    node = soup.select_one("#productTitle")
    if node:
        candidates.append(node.get_text(" ", strip=True))
    for selector in (
        'meta[property="og:title"]', 'meta[name="twitter:title"]',
        'meta[name="title"]',
    ):
        node = soup.select_one(selector)
        if node and node.get("content"):
            candidates.append(str(node.get("content")))
    if soup.title:
        candidates.append(soup.title.get_text(" ", strip=True))
    for node in soup.select('script[type="application/ld+json"]'):
        raw = node.string or node.get_text()
        try:
            data = json.loads(raw)
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                typ = item.get("@type")
                types = typ if isinstance(typ, list) else [typ]
                if any(str(x).lower() == "product" for x in types):
                    name = item.get("name")
                    if isinstance(name, str):
                        candidates.append(name)
                graph = item.get("@graph")
                if isinstance(graph, (list, dict)):
                    stack.append(graph)
    for candidate in candidates:
        title = " ".join(str(candidate).replace("\\u0026", "&").split())
        if title.lower().startswith("amazon.com:"):
            title = title.split(":", 1)[1].strip()
        if len(title) >= 8 and title.lower() not in {"amazon", "amazon.com"}:
            return title
    return ""

async def search_amazon_product_images(product:Dict[str,Any])->List[Dict[str,Any]]:
    """Return images only from the exact Amazon US ASIN page after title identity verification."""
    from bs4 import BeautifulSoup
    from amazon_url import extract_asin_from_url, is_amazon_us_product_url

    asin=str(product.get("asin") or "").strip().upper()
    source_url=str(product.get("url") or product.get("affiliate_url") or "").strip()
    if not re.fullmatch(r"[A-Z0-9]{10}",asin) or not is_amazon_us_product_url(source_url) or extract_asin_from_url(source_url)!=asin:
        logger.error("AMAZON_IMAGE_IDENTITY_REJECT asin=%s url=%s",asin,source_url[:180])
        return []
    page_url=f"https://www.amazon.com/dp/{asin}"
    try:
        async with httpx.AsyncClient(timeout=30,follow_redirects=True,headers={"User-Agent":"Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 Chrome/140 Mobile Safari/537.36","Accept-Language":"en-US,en;q=0.9"}) as client:
            r=await client.get(page_url)
            if r.status_code>=400 or not r.text or asin not in r.text.upper():
                logger.warning("AMAZON_PRODUCT_PAGE_IDENTITY_REJECT asin=%s status=%s",asin,r.status_code)
                return []
            html=r.text
        soup=BeautifulSoup(html,"html.parser")
        page_title=_extract_amazon_product_page_title(html)
        expected=" ".join(str(product.get("name") or product.get("title") or "").split())
        if not page_title or len(page_title)<8 or not expected:
            logger.warning("AMAZON_PRODUCT_TITLE_UNVERIFIED asin=%s page_title=%s expected=%s",asin,page_title[:100],expected[:100])
            return []
        stop={"the","and","for","with","from","this","that","new","best","amazon","product","pack","inch","in","of","to","a","an"}
        def tokens(value):
            return {t for t in re.findall(r"[a-z0-9]+",value.lower()) if len(t)>2 and t not in stop}
        expected_tokens=tokens(expected); page_tokens=tokens(page_title)
        overlap=len(expected_tokens & page_tokens)/max(1,min(len(expected_tokens),len(page_tokens)))
        if len(expected_tokens)<2 or overlap<0.60:
            logger.error("AMAZON_PRODUCT_TITLE_MISMATCH asin=%s expected=%s actual=%s overlap=%.2f",asin,expected[:140],page_title[:140],overlap)
            return []

        found=[]
        def add(value):
            u=str(value or "").strip().replace("\\u0026","&").replace("\\u003d","=")
            if u.startswith("//"): u="https:"+u
            if not u.startswith(("http://","https://")): return
            low=u.lower()
            if not re.search(r"(?:m\.media-amazon\.com|images-na\.ssl-images-amazon\.com)/images/i/",low,re.I): return
            if any(x in low for x in ("amazon_logo","amazon-logo","social_share","prime_logo","prime-logo","auiclients")): return
            u=u.split('"',1)[0].split("'",1)[0].split("<",1)[0].split(">",1)[0].split()[0]
            if u and u not in found: found.append(u)
        for value in re.findall(r'(?:https?:)?//(?:m\.media-amazon\.com|images-na\.ssl-images-amazon\.com)/images/I/[A-Za-z0-9._%+\-]+',html,re.I):
            add(value)
        for value in re.findall(r"""["'](?:large|hiRes|mainUrl|data-old-hires)["']\s*:\s*["']([^"']+)""",html,re.I):
            add(value)
        for value in re.findall(r'https?://m\.media-amazon\.com/images/I/[^"<> \t\r\n]+',html,re.I):
            add(value)
        upgraded=[]
        for value in found:
            value=re.sub(r'\._(?:SL|SX|SY|AC_SL|AC_UL)\d+_\.','.',value)
            if value not in upgraded: upgraded.append(value)
        logger.info("EXACT_ASIN_GALLERY asin=%s title_match=%.2f images=%s",asin,overlap,len(upgraded))
        return [{"url":u,"provider":"amazon_exact_asin_gallery","source":page_url,"source_url":page_url,"asin":asin,"identity_evidence":f"ASIN {asin}; Amazon page title: {page_title}","license":"Amazon product listing gallery","original":True} for u in upgraded[:24]]
    except Exception as exc:
        logger.warning("Amazon exact-ASIN gallery extraction failed asin=%s: %s",asin,str(exc)[:180])
        return []

def _search_queries(product:Dict[str,Any],strategy:Dict[str,Any])->List[str]:
    name=(product.get("name") or "product").strip()
    brand=(product.get("brand") or "").strip()
    focus=(strategy.get("focus") or "product photo").strip()
    base=f"{brand} {name}" if brand and brand.lower() not in name.lower() else name
    return [
        f"{base} official product photo",
        f"{base} {focus} product image",
        f"{base} front product photography",
        f"{base} clean high resolution product photo",
    ]
async def _alternative_identity_ok(c:Dict[str,Any],product:Dict[str,Any])->bool:
    """Require exact-product evidence before accepting a non-Amazon fallback image."""
    src=str(c.get("source") or "")
    candidate_url=str(c.get("url") or "")
    supplied=str(c.get("identity_evidence") or "")
    evidence=(supplied+" "+src+" "+candidate_url).lower()
    asin=str(product.get("asin") or "").lower()
    name=str(product.get("name") or "").lower()
    brand=str(product.get("brand") or "").lower().strip()
    stop={"with","from","this","that","product","official","amazon","new","pack","size","color","the","for","and"}
    tokens=list(dict.fromkeys(t for t in re.findall(r"[a-z0-9][a-z0-9\-]{3,}",name) if t not in stop))
    if asin and asin in evidence: return True
    if brand and brand in evidence and any(t in evidence for t in tokens[:8]): return True
    if sum(1 for t in tokens[:10] if t in evidence)>=2: return True
    # Official-brand image URLs are strong identity evidence when the URL itself
    # contains multiple exact product tokens. This does not bypass legacy quality gates.
    try:
        host=urlparse(candidate_url).netloc.lower()
        brand_token=re.sub(r"[^a-z0-9]","",brand)
        host_token=re.sub(r"[^a-z0-9]","",host)
        if brand_token and brand_token in host_token and sum(1 for t in tokens[:12] if t in evidence)>=2:
            return True
    except Exception: pass
    if src.startswith(("http://","https://")) and not supplied:
        try:
            async with httpx.AsyncClient(timeout=10,follow_redirects=True) as client:
                rr=await client.get(src,headers={"User-Agent":"Mozilla/5.0 PinterestAgent/identity"})
                if rr.status_code<400 and rr.text:
                    page=re.sub(r"<[^>]+>"," ",rr.text).lower()
                    if asin and asin in page: return True
                    if brand and brand in page and any(t in page for t in tokens[:8]): return True
                    if sum(1 for t in tokens[:10] if t in page)>=2: return True
        except Exception: pass
    return False


async def search_verified_web_product_page_images(product:Dict[str,Any],num:int=12)->List[Dict[str,Any]]:
    """Find exact-product retailer/manufacturer pages and extract product images."""
    name=str(product.get("name") or "").strip()
    asin=str(product.get("asin") or "").strip()
    brand=str(product.get("brand") or "").strip()
    if not name and not asin: return []
    queries=[]
    if name: queries.append(" ".join(x for x in [f'"{name}"',brand,"official product"] if x))
    if asin: queries.append(" ".join(x for x in [f'"{asin}"',f'"{name}"'] if x))
    try:
        async with httpx.AsyncClient(timeout=15,follow_redirects=True,headers={"User-Agent":"Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 Chrome/140 Mobile Safari/537.36"}) as client:
            links=[]
            for q in queries:
                r=await client.get("https://www.bing.com/search",params={"q":q,"form":"QBLH"})
                if r.status_code>=400: continue
                html=r.text
                for u in re.findall(r"<h2[^>]*>\\s*<a[^>]+href=[\"']([^\"']+)",html,re.I):
                    u=unquote(u)
                    if "bing.com/ck/a" in u.lower():
                        mm=re.search(r"[?&]u=a1([^&]+)",u,re.I)
                        if mm:
                            try:
                                decoded=base64.urlsafe_b64decode(mm.group(1)+"===" ).decode("utf-8","ignore")
                                if decoded.startswith("http"): u=decoded
                            except Exception: pass
                    if u.startswith("http") and "bing.com" not in u.lower() and u not in links:
                        links.append(u)
            # Keep both search engines: Bing result markup is volatile and
            # a successful Bing response can still yield no usable product pages.
            for q in queries:
                try:
                    dr=await client.get("https://html.duckduckgo.com/html/",params={"q":q},headers={"Referer":"https://duckduckgo.com/"})
                    if dr.status_code>=400: continue
                    for u in re.findall(r"<a[^>]+class=[\"'][^\"']*result__a[^\"']*[\"'][^>]+href=[\"']([^\"']+)",dr.text,re.I):
                        u=unquote(u)
                        if u.startswith("http") and "duckduckgo.com" not in u.lower() and u not in links: links.append(u)
                    for u in re.findall(r"nuddg=([^&\"']+)",dr.text,re.I):
                        u=unquote(u)
                        if u.startswith("http") and "duckduckgo.com" not in u.lower() and u not in links: links.append(u)
                except Exception: pass
            # Add a second ASIN-only query so retailer/device catalog pages that
            # identify the exact product by ASIN are not missed by title queries.
            if asin:
                try:
                    dr=await client.get("https://html.duckduckgo.com/html/",params={"q":f'"{asin}"'},headers={"Referer":"https://duckduckgo.com/"})
                    if dr.status_code<400:
                        for u in re.findall(r"nuddg=([^&\"']+)",dr.text,re.I):
                            u=unquote(u)
                            if u.startswith("http") and "duckduckgo.com" not in u.lower() and u not in links: links.append(u)
                except Exception: pass
            out=[]
            tokens=[t for t in re.findall(r"[a-z0-9][a-z0-9\\-]{3,}",name.lower()) if t not in {"with","from","this","that","product","official","amazon","new","pack","size","color","the","for","and"}]
            for src in links[:12]:
                if any(x in src.lower() for x in ("pinterest.com","shutterstock.com","istockphoto.com","gettyimages.com")): continue
                try:
                    page=await client.get(src)
                    if page.status_code>=400 or not page.text: continue
                    page_html=page.text.replace("\\\\/","/").replace("\\\\u002F","/")
                    evidence=re.sub(r"<[^>]+>"," ",page_html).lower()+" "+src.lower()
                    identity=(bool(asin) and asin.lower() in evidence) or (bool(brand) and brand.lower() in evidence and sum(1 for t in tokens[:10] if t in evidence)>=1) or sum(1 for t in tokens[:10] if t in evidence)>=2
                    if not identity: continue
                    imgs=[]
                    imgs += re.findall(r"<meta[^>]+(?:property|name)=[\"'](?:og:image|twitter:image)[\"'][^>]+content=[\"']([^\"']+)",page_html,re.I)
                    imgs += re.findall(r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]+(?:property|name)=[\"'](?:og:image|twitter:image)[\"']",page_html,re.I)
                    imgs += re.findall(r"\"image\"\\s*:\\s*\"(https?://[^\"\\]+)",page_html,re.I)
                    for u in imgs:
                        u=unquote(u).replace("\\\\/","/")
                        if not u.startswith("http") or any(x.get("url")==u for x in out): continue
                        out.append({"url":u,"provider":"verified_web_product_page","source":src,"identity_evidence":re.sub(r"<[^>]+>"," ",page_html)[:200000],"license":"verified product page","original":True})
                        if len(out)>=num: return out
                except Exception: continue
            logger.info("Verified web product-page image search asin=%s pages=%s images=%s",asin[:20],len(links[:12]),len(out))
            return out
    except Exception as exc:
        logger.warning("Verified web product-page image search unavailable: %s",str(exc)[:220])
        return []
async def choose_candidates(product:Dict[str,Any],strategy:Dict[str,Any],pin_index:int,used_urls:set,agent_mod:Any)->List[Dict[str,Any]]:
    """Return only exact-ASIN Amazon gallery images. Never use generic search fallbacks."""
    from urllib.parse import urlparse
    from amazon_url import extract_asin_from_url, is_amazon_us_product_url

    asin=str(product.get("asin") or "").strip().upper()
    source_url=str(product.get("url") or product.get("affiliate_url") or "").strip()
    if not asin or not is_amazon_us_product_url(source_url) or extract_asin_from_url(source_url)!=asin:
        logger.error("EXACT_ASIN_IMAGE_SOURCE_BLOCKED asin=%s source=%s",asin,source_url[:180])
        return []

    amazon_api=await search_amazon_api_images(product)
    just_one_api=await search_just_one_api_images(product,agent_mod)
    amazon_cdn=await search_amazon_asin_cdn_images(product)
    amazon_page=await search_amazon_product_images(product)
    allowed={"amazon_creators_api","just_one_api_amazon_gallery","amazon_asin_cdn","amazon_exact_asin_gallery"}
    exact=[]
    for item in amazon_api+just_one_api+amazon_cdn+amazon_page:
        if not isinstance(item,dict) or not item.get("url") or item.get("url") in used_urls:
            continue
        if item.get("provider") not in allowed:
            continue
        host=(urlparse(str(item.get("url") or "")).hostname or "").lower()
        if host not in {"m.media-amazon.com","images-na.ssl-images-amazon.com"}:
            continue
        exact.append(dict(item))

    validated=await validate_many(exact)
    validated=[c for c in validated if c.get("provider") in allowed and c.get("url")]
    validated=filter_obvious_non_product(validated,product)
    for item in validated:
        item["asin"]=asin
        item["source_url"]=f"https://www.amazon.com/dp/{asin}"
        item["identity_gate"]="exact_asin_amazon_gallery"
        item["identity_verified"]=True
        item["score"]=score(item,product,str(strategy.get("key","")))
    validated.sort(key=lambda x:(-int(x.get("score") or 0),not bool(x.get("original",False))))
    chosen=await _remove_visual_duplicates(validated,used_urls)
    if not chosen:
        logger.error("EXACT_ASIN_IMAGE_REQUIRED_BLOCKED asin=%s pin=%s; no non-Amazon fallback is permitted",asin,pin_index)
        return []
    logger.info("EXACT_ASIN_IMAGE_ONLY asin=%s pin=%s candidates=%s",asin,pin_index,len(chosen))
    return chosen[:4]


async def validate_base64_image(value:str)->Optional[Dict[str,Any]]:
    if not value:return None
    try:
        import base64
        raw=base64.b64decode(value,validate=True)
        return inspect_image_bytes(raw)
    except Exception:return None

async def choose_best_image(product:Dict[str,Any],strategy:Dict[str,Any],pin_index:int,used_urls:set,agent_mod:Any)->Optional[Dict[str,Any]]:
    candidates=await choose_candidates(product,strategy,pin_index,used_urls,agent_mod)
    if not candidates:return None
    best=candidates[0];used_urls.add(best["url"]);return best
