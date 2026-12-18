"""Runtime wiring: zero-tolerance image sourcing, AI approval, recovery and 40-call cap."""
from __future__ import annotations
import contextvars, logging, re
from typing import Any, Dict
from board_org import detect_product_category, preferred_board_name, find_matching_board, DEFAULT_BOARD_NAME, LEGACY_BOARD_NAMES, LEGACY_BOARD_IDS
from image_quality import choose_candidates
from pin_config import PINS_PER_PRODUCT
if PINS_PER_PRODUCT != 2:
    raise RuntimeError(f"PIN_COUNT_POLICY_BLOCKED: expected exactly 2 Pins per product, configured {PINS_PER_PRODUCT}.")
from ai_quality_gate import review_batch, generate_image, GEMINI_API_KEY, XAI_API_KEY, OPENAI_API_KEY
logger=logging.getLogger("pinterest-agent.wire")
MAX_COMPOSIO_CALLS=40
MAX_RECOVERY_ROUNDS=1
# Two Pins x four targeted image-search queries = 8 calls. Reserve extra capacity
# for one bounded adaptive recovery refresh without exceeding the job budget.
MAX_IMAGE_SEARCH_CALLS=25
_call_budget=contextvars.ContextVar("pinterest_call_budget",default=None)
class CallBudget:
    def __init__(self,maximum=MAX_COMPOSIO_CALLS):
        self.maximum=maximum; self.used=0; self.image_search_invocations=0; self.pexels_invocations=0
    def reserve(self,slug):
        if self.used>=self.maximum: raise RuntimeError(f"Composio hard job budget exhausted ({self.maximum} calls); stopping safely.")
        self.used+=1; logger.info("Composio budget %s/%s %s",self.used,self.maximum,slug)
async def _static_capabilities(agent_mod):
    return {"composio_search_image":{"connected":bool(getattr(agent_mod,"COMPOSIO_API_KEY","")),"executable":True,"production_tested":False,"kind":"image_search","reason":"Four image-source checks per Pin, with one adaptive recovery round available."},"pexels":{"connected":True,"executable":True,"production_tested":False,"kind":"image_search","reason":"Pexels via Composio only when the normal Composio image route is unavailable."},"openai_chatgpt_review":{"connected":bool(OPENAI_API_KEY),"executable":bool(OPENAI_API_KEY),"kind":"visual_quality","reason":"First-priority OpenAI/ChatGPT-compatible visual review when configured."},"gemini_review":{"connected":bool(GEMINI_API_KEY),"executable":bool(GEMINI_API_KEY),"kind":"visual_quality","reason":"Gemini first-pass visual review."},"ai_generation":{"connected":bool(XAI_API_KEY or OPENAI_API_KEY),"executable":bool(XAI_API_KEY or OPENAI_API_KEY),"kind":"image_generation","reason":"Second-stage fallback only."},"pinterest":{"connected":True,"executable":True,"production_tested":True,"kind":"publish","reason":"Existing pipeline."}}
def apply_agent_wiring(agent_mod:Any)->None:
    orig_research=agent_mod.research_product; orig_run=agent_mod.run_composio_tool; orig_publish=agent_mod.publish_and_verify
    async def budgeted_run(slug:str,args:Dict[str,Any],retries:int=2):
        b=_call_budget.get()
        if b is None:
            # Amazon discovery runs in the scheduler before a per-product publish
            # job exists. Permit exactly one auth-free Amazon search call in its
            # own isolated budget; all other out-of-job Composio calls remain blocked.
            if slug not in {"COMPOSIO_SEARCH_AMAZON", "JUST_ONE_API_AMAZON_SEARCH_PRODUCTS"}:
                raise RuntimeError("Composio execution attempted outside managed job budget.")
            discovery_budget=CallBudget(maximum=1)
            token=_call_budget.set(discovery_budget)
            try:
                discovery_budget.reserve(slug)
                transport=getattr(agent_mod,"_composio_transport_executor",None)
                if transport is not None:
                    return await transport(slug,args or {},retries=0)
                return await orig_run(slug,args or {},retries=0)
            finally:
                _call_budget.reset(token)
        if slug=="PEXELS_SEARCH_PHOTOS":
            if b.pexels_invocations>=5:return {}
            b.pexels_invocations+=1
        if slug=="COMPOSIO_SEARCH_IMAGE":
            if b.image_search_invocations>=MAX_IMAGE_SEARCH_CALLS:
                raise RuntimeError(f"Adaptive image-search budget exhausted ({MAX_IMAGE_SEARCH_CALLS} calls).")
            b.image_search_invocations+=1
        b.reserve(slug)
        transport = getattr(agent_mod, "_composio_transport_executor", None)
        if transport is not None:
            return await transport(slug, args or {}, retries=0)
        return await orig_run(slug,args or {},retries=0)
    async def strict_publish(board_id,title,description,alt_text,image_mode,image_value,link,job_store,job_id,pin_index):
        # Dynamic lookup: runtime_hardening.install() replaces agent_mod.publish_and_verify
        # after this wiring. Never call the captured pre-hardening orig_publish (it bypassed
        # the budgeted runner). If hardening has not run yet, fall back to orig_publish.
        current = getattr(agent_mod, "publish_and_verify", None)
        if current is not None and current is not strict_publish and getattr(agent_mod, "_runtime_publish_hardening_installed", False):
            return await current(board_id,title,description,alt_text,image_mode,image_value,link,job_store,job_id,pin_index)
        return await orig_publish(board_id,title,description,alt_text,image_mode,image_value,link,job_store,job_id,pin_index)
    async def research(url,job_store,job_id):
        # The submitted Amazon US product URL is the source of truth. Research may
        # enrich metadata, but it must never replace the destination with another ASIN.
        from amazon_url import extract_asin_from_url, is_amazon_us_product_url, canonicalize_amazon_product_url
        source_asin = extract_asin_from_url(url)
        if not source_asin or not is_amazon_us_product_url(url):
            raise RuntimeError("PRODUCT_SOURCE_URL_BLOCKED: provide a full Amazon US /dp/ASIN product URL; no Pins published.")
        p=await orig_research(url,job_store,job_id)
        researched_asin = str(p.get("asin") or extract_asin_from_url(p.get("url") or p.get("affiliate_url") or "") or "").strip().upper()
        if researched_asin != source_asin:
            raise RuntimeError(f"PRODUCT_IDENTITY_BLOCKED: source ASIN {source_asin} does not match researched ASIN {researched_asin or 'missing'}; no Pins published.")
        canonical = canonicalize_amazon_product_url(url, tag="desiredplus-20")
        p["asin"] = source_asin
        p["url"] = canonical
        p["affiliate_url"] = canonical
        p["category"]=detect_product_category(p); return p
    async def board(product,job_store,job_id):
        job_store.update(job_id,progress="Selecting Pinterest board")
        data=await budgeted_run("PINTEREST_LIST_BOARDS",{}); items=data.get("items") or data.get("boards") or []
        from board_org import classify_with_confidence
        from board_balance import resolve_board_with_balance
        info=classify_with_confidence(product)
        category=(info.get("category") or product.get("category") or "general").lower()
        confidence=(info.get("confidence") or "LOW").upper()
        # Core rule: live counts → relevance-first assignment with balance metadata
        resolved=resolve_board_with_balance(product,items)
        product["category"]=resolved.get("category") or category
        product["board_confidence"]=resolved.get("confidence") or confidence
        product["board_balance"]=resolved.get("balance")
        product["board_assignment_reason"]=resolved.get("reason")
        mid=resolved.get("board_id")
        if mid:
            if str(mid) in LEGACY_BOARD_IDS:raise RuntimeError("Legacy board ID selected for a new Pin; refusing publication.")
            for b in items:
                bid=str(b.get("id") or b.get("board_id") or "")
                if bid==str(mid) and (b.get("name") or "").strip() in LEGACY_BOARD_NAMES:raise RuntimeError("Legacy board name selected for a new Pin; refusing publication.")
            # Confirm the live board still exists
            live_ids={str(b.get("id") or b.get("board_id") or "") for b in items}
            if str(mid) in live_ids:
                return str(mid)
        # Fallback to previous name-based match if balance resolver missed a live id
        preferred=preferred_board_name(category)
        mid=find_matching_board(items,preferred)
        if mid:
            if str(mid) in LEGACY_BOARD_IDS:raise RuntimeError("Legacy board ID selected for a new Pin; refusing publication.")
            for b in items:
                bid=str(b.get("id") or b.get("board_id") or "")
                if bid==str(mid) and (b.get("name") or "").strip() in LEGACY_BOARD_NAMES:raise RuntimeError("Legacy board name selected for a new Pin; refusing publication.")
            product["category"]=category
            product["board_confidence"]=confidence
            return mid
        if category not in ("general",) and confidence in ("HIGH","MEDIUM"):
            raise RuntimeError(
                f"Intended board {preferred!r} unavailable for category {category!r} "
                f"(confidence={confidence}); refusing Everything Else fallback."
            )
        fallback=find_matching_board(items,DEFAULT_BOARD_NAME)
        if fallback:
            if str(fallback) in LEGACY_BOARD_IDS:raise RuntimeError("Legacy board ID selected as fallback; refusing publication.")
            product["category"]=category
            product["board_confidence"]=confidence
            return fallback
        raise RuntimeError("No verified permanent Pinterest board is available for this product; automatic board creation is disabled.")
    def build_review_items(pins,product):
        return [{"image_ref":p["image_ref"],"metadata":{"pin_number":p["pin_number"],"strategy":p["strategy"]["name"],"title":p["seo"]["title"],"description":p["seo"]["description"],"product":product.get("name"),"brand":product.get("brand"),"image_score":p["image"].get("score"),"image_provider":p["image"].get("provider"),"image_source":p["image"].get("source") or p["image"].get("license") or "","dimensions":[p["image"].get("width"),p["image"].get("height")],"trusted_image_urls":(product.get("images") or [])[:6]}} for p in pins]
    def failed_indexes(review,pin_count):
        approved={int(x) for x in (review.get("approved_indexes") or []) if str(x).isdigit()}
        return {i for i in range(1,pin_count+1) if i not in approved}
    async def process(job_id,url,job_store):
        token=_call_budget.set(CallBudget()); b=_call_budget.get()
        try:
            url=url.strip(); m=re.search(r"https?://\S+",url)
            if m:url=m.group(0).rstrip(".,)]")
            if not url.startswith("http"):raise RuntimeError("A valid product/affiliate URL is required.")
            product=await research(url,job_store,job_id); seo=agent_mod.build_four_seo(product); board_id=await board(product,job_store,job_id)
            used=set(); pins=[]; resources=set()
            for i,strategy in enumerate(agent_mod.STRATEGIES[:PINS_PER_PRODUCT],1):
                candidates=await choose_candidates(product,strategy,i,used,agent_mod)
                # Shared image engine is the same for /submit and Amazon jobs; no path may
                # bypass the content gate or re-enable the old Pillow placeholder fallback.
                if not candidates:
                    generated=None
                    if generated:
                        try:
                            from image_quality import validate_base64_image
                            checked=await validate_base64_image(str(generated.get("value") or ""))
                            if checked:
                                generated=dict(generated)
                                generated.update(checked,content_gate="passed")
                            else:
                                generated=None
                        except Exception:
                            generated=None
                    if not generated:
                        raise RuntimeError(f"Pin {i}: no trustworthy image source survived; publication is fail-closed.")
                    candidates=[generated]
                best=candidates[0]
                if best.get("url"):used.add(best["url"])
                resources.add(best.get("provider") or "unknown")
                ref=best.get("url") or (f"data:image/jpeg;base64,{best['value']}" if best.get("value") else "")
                if not ref:raise RuntimeError(f"Pin {i}: selected image has no usable media.")
                pins.append({"pin_number":i,"strategy":strategy,"seo":seo[i-1],"image":best,"image_ref":ref,"candidate_count":len(candidates),"candidate_pool":candidates[:12],"candidate_cursor":0})
            review=None; recovery_rounds=0
            while True:
                review_items=build_review_items(pins,product)
                job_store.update(job_id,progress="Internal image review" if not recovery_rounds else f"Internal re-review after automatic recovery round {recovery_rounds}")
                review=await review_batch(review_items,composio_run=budgeted_run if (getattr(agent_mod,"COMPOSIO_API_KEY","") and not XAI_API_KEY) else None)
                failed=failed_indexes(review,len(pins))
                # Partial approval is sufficient; only valid, individually verified Pins are published.
                if not failed:
                    break
                if recovery_rounds>=MAX_RECOVERY_ROUNDS:
                    break
                replaced=0; refreshed=False
                for idx in sorted(failed):
                    p=pins[idx-1]; pool=p.get("candidate_pool") or []; cursor=int(p.get("candidate_cursor") or 0); next_candidate=None
                    while cursor+1<len(pool):
                        cursor+=1; c=pool[cursor]; u=c.get("url")
                        if not u or u not in used:next_candidate=c;break
                    p["candidate_cursor"]=cursor
                    if not next_candidate and not refreshed and b.image_search_invocations+3<=MAX_IMAGE_SEARCH_CALLS:
                        extra=await choose_candidates(product,p["strategy"],idx,used,agent_mod); refreshed=True
                        if extra:
                            p["candidate_pool"]=(pool or [])+extra; pool=p["candidate_pool"]; cursor=int(p.get("candidate_cursor") or 0)
                            while cursor+1<len(pool):
                                cursor+=1; c=pool[cursor]; u=c.get("url")
                                if not u or u not in used:next_candidate=c;break
                            p["candidate_cursor"]=cursor
                    if next_candidate:
                        old=p["image"]; old_url=old.get("url")
                        if old_url:used.discard(old_url)
                        p["image"]=next_candidate
                        p["image_ref"]=next_candidate.get("url") or ("data:image/jpeg;base64,"+str(next_candidate.get("value") or ""))
                        p["candidate_count"]=len(p.get("candidate_pool") or [])
                        if next_candidate.get("url"):used.add(next_candidate["url"])
                        resources.add(next_candidate.get("provider") or "unknown"); replaced+=1
                if replaced==0:break
                recovery_rounds+=1
            published=[]; errors=[]
            # Product relevance is a hard publication gate. A technically valid image is not publishable unless the deterministic reviewer confirms exact-product evidence.
            approved_indexes={int(x) for x in (review.get("approved_indexes") or []) if str(x).isdigit()}
            logger.info("Internal review advisory result raw_approved=%s scores=%s final_reviewer=%s; publication set=%s", review.get("approved_indexes"), review.get("scores"), review.get("final_reviewer"), sorted(approved_indexes))
            for p in pins:
                if p["pin_number"] not in approved_indexes:
                    errors.append({"pin_number":p["pin_number"],"error":"Rejected by visual quality reviewer; not published"})
                    continue
                s=p["seo"]; im=p["image"]
                try:
                    from urllib.parse import urlparse
                    from amazon_url import extract_asin_from_url
                    expected_asin=str(product.get("asin") or "").strip().upper()
                    image_asin=str(im.get("asin") or "").strip().upper()
                    source_asin=extract_asin_from_url(str(im.get("source_url") or ""))
                    image_host=(urlparse(str(im.get("url") or im.get("value") or "")).hostname or "").lower()
                    allowed_image_providers={"amazon_creators_api","amazon_asin_cdn","amazon_exact_asin_gallery"}
                    if (im.get("provider") not in allowed_image_providers or image_asin!=expected_asin or source_asin!=expected_asin or image_host not in {"m.media-amazon.com","images-na.ssl-images-amazon.com"}):
                        raise RuntimeError(f"EXACT_ASIN_IMAGE_REQUIRED: blocked provider={im.get('provider')} image_asin={image_asin or 'missing'} expected_asin={expected_asin or 'missing'} source_asin={source_asin or 'missing'} host={image_host or 'missing'}.")
                    from image_quality import validate_base64_image, inspect_image_content
                    if im.get("mode") == "base64":
                        final_check=await validate_base64_image(str(im.get("value") or ""))
                    else:
                        final_check=await inspect_image_content(str(im.get("value") or im.get("url") or ""))
                    if not final_check:
                        raise RuntimeError(f"Pin {p['pin_number']}: final image byte validation failed; publication blocked.")
                    im.update(final_check, content_gate="passed", final_image_validation="passed")
                    if im.get("provider") == "pillow_card":
                        raise RuntimeError("Pillow placeholder image is never publishable.")
                    dest_url=(product.get("url") or product.get("affiliate_url") or url)
                    r=await agent_mod.publish_and_verify(
                        board_id=board_id,
                        title=s["title"],
                        description=s["description"],
                        alt_text=s["alt_text"],
                        image_mode=im.get("mode","url"),
                        image_value=im.get("value") or im.get("url"),
                        link=dest_url,
                        job_store=job_store,
                        job_id=job_id,
                        pin_index=p["pin_number"],
                    )
                    if im.get("_fingerprint"):
                        try:
                            from image_fingerprint import register_fingerprint
                            from amazon_url import extract_asin_from_url
                            register_fingerprint(im["_fingerprint"], pin_id=str(r.get("pin_id") or ""), job_id=job_id, asin=str(extract_asin_from_url(dest_url) or ""))
                        except Exception as fp_error:
                            logger.warning("Visual fingerprint registry update failed for pin=%s: %s", p["pin_number"], fp_error)
                    published.append({"pin_number":p["pin_number"],"strategy":p["strategy"]["name"],"image_provider":im.get("provider"),"image_id":im.get("id"),"image_score":im.get("score"),"dimensions":[im.get("width"),im.get("height")],"candidate_count":p["candidate_count"],"title":s["title"],"keywords":s.get("keywords"),"image_validation":"passed","post_publish_image_validation":bool(r.get("verified")),"visual_fingerprint_registered":bool(im.get("_fingerprint")),**r})
                except Exception as e:
                    logger.error("Pinterest publish/verify failed pin=%s: %s", p["pin_number"], e, exc_info=True)
                    errors.append({"pin_number":p["pin_number"],"error":str(e)})
            logger.info("Pinterest publication summary published=%s errors=%s", len(published), errors)
            if not published:raise RuntimeError("No Pins were successfully published and verified.")
            return {"product_name":product.get("name"),"source_url":url,"affiliate_url":product.get("url") or product.get("affiliate_url") or url,"category":product.get("category"),"capabilities":await _static_capabilities(agent_mod),"resources_used":sorted(resources),"pins_planned":PINS_PER_PRODUCT,"pins_published":len(published),"pins_failed":len(errors),"failed_pin_indexes":[e.get("pin_number") for e in errors],"board_id":board_id,"pins":published,"errors":errors,"ai_quality_review":review,"recovery_rounds":recovery_rounds,"composio_call_budget":{"used":b.used,"maximum":b.maximum,"remaining":b.maximum-b.used,"image_search_calls":b.image_search_invocations,"external_visual_review_calls":0},"summary":f"{len(published)}/{PINS_PER_PRODUCT} Pins published and independently verified; successful Pins preserved and failed Pins reported."}
        finally:_call_budget.reset(token)
    agent_mod.run_composio_tool=budgeted_run; agent_mod.publish_and_verify=strict_publish; agent_mod.probe_capabilities=lambda:_static_capabilities(agent_mod); agent_mod.research_product=research; agent_mod.select_or_create_board=board; agent_mod.process_pinterest_job=process
    logger.info("Zero-tolerance image sourcing + multi-angle comparison + adaptive recovery + 40-call budget + strict board routing/verification wiring applied")
