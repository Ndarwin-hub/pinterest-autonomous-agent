#!/usr/bin/env python3
"""Isolated worker for one Pinterest niche account. Never defaults to Desired Plus+."""
import os, sys, re, json, time, uuid, asyncio, logging, hashlib, base64
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlparse
import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("premium-multi-account")

ROOT = Path(os.environ["PIN_A_REPO_DIR"]).resolve()
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
STATE_DIR = Path(os.environ["ACCOUNT_STATE_DIR"]).resolve()
STATE_DIR.mkdir(parents=True, exist_ok=True)
os.environ["DATA_DIR"] = str(STATE_DIR)
os.environ["DAILY_LEDGER_DB_PATH"] = str(STATE_DIR / "amazon_daily_ledger.db")
os.environ["PUBLISHED_DB_PATH"] = str(STATE_DIR / "published_products.db")
os.environ["PUBLICATION_GUARD_DB"] = str(STATE_DIR / "pinterest_publication_guard.db")
os.environ["QUOTA_DB_PATH"] = str(STATE_DIR / "quota_ledger.db")
os.environ["AMAZON_SCHEDULER_MODE"] = "external"
os.environ["AMAZON_SCHEDULER_ENABLED"] = "false"
os.environ["AMAZON_DISCOVERY_DISABLED"] = "0"
os.environ["PIN_A_DISABLE_CATEGORY_CHECK"] = "1"
os.environ.setdefault("PIN_A_DISABLE_COMPOSIO_AMAZON", "1")
os.environ["RAILWAY_VIDEO_RENDERING_ENABLED"] = "false"
os.environ["PIN_A_WEB_URL"] = ""
os.environ["PIN_A_WORKER_SECRET"] = ""
os.environ["LOG_LEVEL"] = "INFO"

API_KEY = os.environ.get("COMPOSIO_API_KEY", "").strip()
API_MODE = "connect" if API_KEY.startswith("ck_") else ("platform" if API_KEY.startswith("ak_") else "invalid")
PIN_ACCOUNT = os.environ.get("COMPOSIO_PINTEREST_ACCOUNT_ID", "").strip()
DRIVE_ACCOUNT = os.environ.get("COMPOSIO_GOOGLEDRIVE_ACCOUNT_ID", "googledrive_keck-oer").strip()
JUST_ONE_API_ACCOUNT = os.environ.get("COMPOSIO_JUST_ONE_API_ACCOUNT_ID", "").strip()
GITHUB_ACCOUNT = os.environ.get("COMPOSIO_GITHUB_ACCOUNT_ID", "").strip()
GITHUB_OWNER = os.environ.get("PIN_A_GITHUB_OWNER", "Ndarwin-hub").strip()
GITHUB_REPO = os.environ.get("PIN_A_GITHUB_REPO", "pinterest-autonomous-agent").strip()
GITHUB_BRANCH = os.environ.get("PIN_A_GITHUB_BRANCH", "pinterest-multi-account-data").strip()
EXPECTED_USERNAME = os.environ["EXPECTED_PIN_USERNAME"].strip()
EXPECTED_USER_ID = os.environ["EXPECTED_PIN_USER_ID"].strip()
NICHE = os.environ["PIN_A_NICHE"]
BOARD_NAME = os.environ["PIN_A_BOARD_NAME"]
BOARD_DESCRIPTION = os.environ["PIN_A_BOARD_DESCRIPTION"]
QUERIES = json.loads(os.environ["PIN_A_SEARCH_QUERIES"])
ALLOWED_TERMS = [x.lower() for x in json.loads(os.environ["PIN_A_ALLOWED_TERMS"])]
MIN_PRICE = float(os.environ.get("PIN_A_MIN_PRICE", "0"))
DRY_RUN = os.environ.get("PIN_A_DRY_RUN", "true").lower() in ("1", "true", "yes")
DAILY_TARGET = 5
PINS_PER_PRODUCT = 2
AFFILIATE_TAG = "desiredplus-20"
DESIRED_PLUS_ACCOUNT = "pinterest_naker-shoya"
DESIRED_PLUS_STATE_FILE_ID = os.environ.get("DESIRED_PLUS_STATE_FILE_ID", "11I1b6ZAdGKMgcBnWlgN3dj0dhE15y79o")
if API_MODE == "invalid":
    raise RuntimeError("COMPOSIO_KEY_TYPE_UNSUPPORTED: expected a Composio For You consumer key (ck_) or Platform project key (ak_).")
if not PIN_ACCOUNT or PIN_ACCOUNT == DESIRED_PLUS_ACCOUNT:
    raise RuntimeError("ACCOUNT_SELECTION_BLOCKED: explicit new-account connection ID required; Desired Plus+ is excluded.")

MCP_URL = "https://connect.composio.dev/mcp"
MCP_SESSION_ID = None
MCP_RPC_ID = 0
TOOL_NAMES = {}
_HTTP = httpx.AsyncClient(timeout=120, follow_redirects=True)
_SEARCH_DONE = False

def _decode(resp):
    if resp.status_code >= 400:
        raise RuntimeError(f"COMPOSIO_MCP_HTTP_{resp.status_code}: {resp.text[:600]}")
    raw = resp.text or ""
    if "text/event-stream" in resp.headers.get("content-type", "") or raw.startswith("event:") or "\ndata:" in raw:
        chunks = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
        return json.loads("\n".join(chunks)) if chunks else {}
    return resp.json() if raw.strip() else {}

async def rpc(method, params=None, notification=False):
    global MCP_SESSION_ID, MCP_RPC_ID
    MCP_RPC_ID += 1
    headers = {"x-consumer-api-key": API_KEY, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if MCP_SESSION_ID:
        headers["Mcp-Session-Id"] = MCP_SESSION_ID
        headers["MCP-Protocol-Version"] = "2025-03-26"
    body = {"jsonrpc": "2.0", "method": method}
    if not notification:
        body["id"] = MCP_RPC_ID
    if params is not None:
        body["params"] = params
    resp = await _HTTP.post(MCP_URL, headers=headers, json=body)
    sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
    if sid:
        MCP_SESSION_ID = sid
    if notification and resp.status_code in (200, 202, 204):
        return {}
    payload = _decode(resp)
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError("COMPOSIO_RPC_ERROR: " + str(payload["error"])[:500])
    return payload.get("result", payload) if isinstance(payload, dict) else payload

def _find_session(obj):
    if isinstance(obj, dict):
        s = obj.get("session")
        if isinstance(s, dict) and s.get("id"):
            return str(s["id"])
        if obj.get("session_id"):
            return str(obj["session_id"])
        for v in obj.values():
            found = _find_session(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_session(v)
            if found:
                return found
    return None

async def initialize():
    global TOOL_NAMES, _SEARCH_DONE
    if API_MODE == "platform":
        # Platform API mode is deliberately account-scoped on every request.
        # The exact connected_account_id is supplied for each toolkit in execute().
        _SEARCH_DONE = True
        log.info("COMPOSIO_PLATFORM_API_READY account=%s", EXPECTED_USERNAME)
        return
    init = await rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "pinterest-premium-multi-account", "version": "1.0"}})
    await rpc("notifications/initialized", {}, notification=True)
    listed = await rpc("tools/list", {})
    for t in (listed.get("tools") or []):
        TOOL_NAMES[str(t.get("name") or "").upper()] = str(t.get("name") or "")
    if "COMPOSIO_SEARCH_TOOLS" not in TOOL_NAMES or "COMPOSIO_MULTI_EXECUTE_TOOL" not in TOOL_NAMES:
        raise RuntimeError("COMPOSIO_META_TOOLS_MISSING")
    search_args = {
        "queries": [
            {"use_case": "Pinterest profile, board listing, board creation, Pin creation and Pin retrieval for an explicitly selected connected account."},
            {"use_case": "Google Drive download an existing JSON state file for read-only Desired Plus+ duplicate-history seeding."},
            {"use_case": "GitHub read repository file contents and create or update JSON files in a dedicated data branch for separate account queues and ledgers."},
            {"use_case": "Amazon US product search and exact product image validation for niche-specific affiliate Pins."}
        ],
        "search_strategy": "auto",
        "session": {"generate_id": True}
    }
    searched = await rpc("tools/call", {"name": TOOL_NAMES["COMPOSIO_SEARCH_TOOLS"], "arguments": search_args})
    if isinstance(searched, dict) and searched.get("isError"):
        raise RuntimeError("COMPOSIO_TOOL_SEARCH_FAILED")
    session_id = _find_session(searched)
    if not session_id:
        # Some MCP servers return the generated session at the top-level result.
        session_id = _find_session(listed)
    if not session_id:
        raise RuntimeError("COMPOSIO_SESSION_ID_MISSING")
    os.environ["PIN_A_COMPOSIO_SESSION_ID"] = session_id
    _SEARCH_DONE = True
    log.info("COMPOSIO_MCP_READY account=%s", EXPECTED_USERNAME)

def _unwrap_tool_data(value):
    if not isinstance(value, dict):
        return value
    if value.get("successful") is False:
        raise RuntimeError(str(value.get("error") or value.get("message") or "Composio tool failed")[:500])
    if isinstance(value.get("data"), dict):
        return value["data"]
    return value

async def execute(slug, arguments=None, account_override=None, retries=1):
    if not _SEARCH_DONE:
        raise RuntimeError("COMPOSIO_NOT_INITIALIZED")
    slug = str(slug).upper()
    args = dict(arguments or {})
    if slug == "COMPOSIO_SEARCH_AMAZON":
        if not JUST_ONE_API_ACCOUNT:
            raise RuntimeError("JUST_ONE_API_NOT_CONNECTED")
        q = str(args.get("keyword") or args.get("query") or args.get("search_query") or "").strip()
        page = max(1, int(args.get("page") or 1))
        slug = "JUST_ONE_API_AMAZON_SEARCH_PRODUCTS"
        args = {"keyword": q, "country": "US", "page": page, "sort_by": "RELEVANCE", "product_condition": "NEW"}

    account_id = None
    if slug.startswith("PINTEREST_"):
        account_id = account_override or PIN_ACCOUNT
    elif slug.startswith("GOOGLEDRIVE_"):
        account_id = DRIVE_ACCOUNT
    elif slug.startswith("GITHUB_"):
        account_id = GITHUB_ACCOUNT
        if not account_id:
            raise RuntimeError("GITHUB_ACCOUNT_SELECTION_REQUIRED")
    elif slug.startswith("JUST_ONE_API_"):
        account_id = JUST_ONE_API_ACCOUNT
        if not account_id:
            raise RuntimeError("JUST_ONE_API_NOT_CONNECTED")

    attempts = 1 if slug == "PINTEREST_CREATE_PIN" else max(1, int(retries) + 1)
    last = None
    for n in range(attempts):
        try:
            if API_MODE == "platform":
                payload = {"arguments": args, "version": "latest", "dangerously_skip_version_check": True}
                if account_id:
                    payload["connected_account_id"] = account_id
                response = await _HTTP.post(
                    "https://backend.composio.dev/api/v3.1/tools/execute/" + slug,
                    headers={"x-api-key": API_KEY, "Content-Type": "application/json"},
                    json=payload
                )
                try:
                    raw = response.json()
                except Exception:
                    raw = {"message": response.text}
                if response.status_code >= 400:
                    detail = raw.get("error") or raw.get("message") or response.text
                    raise RuntimeError(f"{slug} HTTP {response.status_code}: {str(detail)[:500]}")
                if isinstance(raw, dict) and raw.get("successful") is False:
                    raise RuntimeError(f"{slug} unsuccessful: {str(raw.get('error') or raw.get('message') or raw)[:500]}")
                return _unwrap_tool_data(raw.get("data") if isinstance(raw, dict) and "data" in raw else raw)

            if slug not in TOOL_NAMES and slug not in ("JUST_ONE_API_AMAZON_SEARCH_PRODUCTS",):
                raise RuntimeError("COMPOSIO_TOOL_NOT_DISCOVERED: " + slug)
            item = {"tool_slug": slug, "arguments": args}
            if account_id:
                item["account"] = account_id
            call_args = {
                "session_id": os.environ["PIN_A_COMPOSIO_SESSION_ID"],
                "thought": "Execute a scoped operation with an explicitly selected connected account for the premium multi-account Pinterest workflow.",
                "sync_response_to_workbench": False,
                "memory": {},
                "current_step": "MULTI_ACCOUNT_PINTEREST_WORKER",
                "current_step_metric": slug,
                "tools": [item]
            }
            raw = await rpc("tools/call", {"name": TOOL_NAMES["COMPOSIO_MULTI_EXECUTE_TOOL"], "arguments": call_args})
            if isinstance(raw, dict) and raw.get("isError"):
                raise RuntimeError(str(raw.get("content") or raw)[:600])
            parsed = raw.get("structuredContent") if isinstance(raw, dict) else None
            if not isinstance(parsed, dict):
                parsed = raw
                if isinstance(raw, dict):
                    for block in raw.get("content", []):
                        if block.get("type") == "text":
                            try:
                                parsed = json.loads(block.get("text", "{}"))
                                break
                            except Exception:
                                pass
            results = ((parsed or {}).get("data") or {}).get("results") or (parsed or {}).get("results") or []
            if not results:
                raise RuntimeError("COMPOSIO_MULTI_EXECUTE_EMPTY_RESULT")
            first = results[0]
            response_data = first.get("response") or {}
            if response_data.get("successful") is False:
                raise RuntimeError(str(response_data.get("error") or response_data.get("message") or "tool failed")[:600])
            data = response_data.get("data")
            if data is None:
                data = response_data.get("data_preview")
            return _unwrap_tool_data(data if data is not None else response_data)
        except Exception as exc:
            last = exc
            if n + 1 < attempts:
                await asyncio.sleep(min(2 ** n, 5))
    raise RuntimeError(f"COMPOSIO_EXECUTION_FAILED {slug}: {last}")

async def list_boards(account_override=None):
    items, cursor = [], None
    for _ in range(20):
        args = {"page_size": 250}
        if cursor:
            args["bookmark"] = cursor
        data = await execute("PINTEREST_LIST_BOARDS", args, account_override=account_override)
        items.extend(data.get("items") or data.get("boards") or [])
        cursor = data.get("next_cursor") or data.get("bookmark")
        if not cursor:
            break
    return items

def _asin_from_url(value):
    m = re.search(r"(?:/dp/|/gp/product/|/gp/aw/d/)([A-Z0-9]{10})(?:[/?]|$)", str(value or ""), re.I)
    return m.group(1).upper() if m else ""

async def drive_find(name):
    data = await execute("GOOGLEDRIVE_FIND_FILE", {"q": "name = '%s' and trashed = false" % name, "pageSize": 20, "fields": "files(id,name,mimeType,modifiedTime)"})
    files = data.get("files") or []
    exact = [f for f in files if f.get("name") == name]
    if len(exact) > 1:
        raise RuntimeError("DUPLICATE_DRIVE_LEDGER_FILES: " + name)
    return exact[0] if exact else None

async def drive_create(name, description):
    data = await execute("GOOGLEDRIVE_CREATE_FILE", {"name": name, "mimeType": "application/json", "description": description})
    file_id = str(data.get("id") or "")
    if not file_id:
        raise RuntimeError("DRIVE_CREATE_UNCONFIRMED: " + name)
    return file_id

async def drive_read(file_id, default):
    data = await execute("GOOGLEDRIVE_DOWNLOAD_FILE", {"fileId": file_id})
    content = data.get("downloaded_file_content") or {}
    if isinstance(content, str):
        try: content = json.loads(content)
        except Exception: content = {}
    url = content.get("s3url") if isinstance(content, dict) else ""
    if not url:
        return default
    resp = await _HTTP.get(url)
    resp.raise_for_status()
    try:
        value = json.loads(resp.text)
        return value if isinstance(value, dict) else default
    except Exception:
        return default

def persistent_path(name):
    if name == "pinterest_multi_global_asin_ledger_v1.json":
        return "multi-account-data/global_asin_ledger_v1.json"
    if name.startswith("pinterest_multi_ledger_"):
        username = name[len("pinterest_multi_ledger_"):].removesuffix("_v1.json")
        return f"multi-account-data/ledger_{username}_v1.json"
    if name.startswith("pinterest_multi_queue_"):
        username = name[len("pinterest_multi_queue_"):].removesuffix("_v1.json")
        return f"multi-account-data/queue_{username}_v1.json"
    return "multi-account-data/" + name

async def github_read(path):
    data = await execute("GITHUB_GET_REPOSITORY_CONTENT", {
        "owner": GITHUB_OWNER, "repo": GITHUB_REPO, "path": path, "ref": GITHUB_BRANCH
    })
    item = data.get("content")
    if isinstance(item, list):
        if len(item) != 1:
            raise RuntimeError("GITHUB_LEDGER_FILE_LOOKUP_AMBIGUOUS: " + path)
        item = item[0]
    if not isinstance(item, dict) or not item.get("content"):
        raise RuntimeError("GITHUB_LEDGER_CONTENT_MISSING: " + path)
    raw = str(item["content"])
    if str(item.get("encoding") or "").lower() == "base64":
        raw = base64.b64decode(raw).decode("utf-8")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise RuntimeError("GITHUB_LEDGER_SCHEMA_INVALID: " + path)
    return value

async def github_write(path, state):
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"), default=str)
    result = await execute("GITHUB_CREATE_OR_UPDATE_FILE_CONTENTS", {
        "owner": GITHUB_OWNER, "repo": GITHUB_REPO, "path": path,
        "branch": GITHUB_BRANCH, "message": "chore: update Pinterest multi-account state",
        "content": payload
    })
    content = result.get("content") or {}
    if str(content.get("path") or "") != path:
        raise RuntimeError("GITHUB_LEDGER_WRITE_UNCONFIRMED: " + path)
    return True

async def drive_write(file_id, state):
    # Compatibility wrapper: file_id is now a path on the dedicated GitHub data branch.
    return await github_write(str(file_id), state)

async def drive_state(name, description, default):
    path = persistent_path(name)
    try:
        state = await github_read(path)
    except Exception as exc:
        message = str(exc).lower()
        if "404" not in message and "not found" not in message and "no such file" not in message:
            raise
        await github_write(path, default)
        state = default
    return path, state

async def seed_desired_plus_asins():
    state = {}
    try:
        state = await drive_read(DESIRED_PLUS_STATE_FILE_ID, {})
    except Exception as exc:
        log.warning("DESIRED_PLUS_LEDGER_READ_FAILED %s", str(exc)[:180])
    profile = await execute("PINTEREST_GET_PROFILE", {}, account_override=DESIRED_PLUS_ACCOUNT)
    if str(profile.get("username") or "").lower() != "desired_plus" or str(profile.get("id") or "") != "987907005668884728":
        raise RuntimeError("DESIRED_PLUS_READ_ONLY_SEED_IDENTITY_MISMATCH")
    boards = await list_boards(account_override=DESIRED_PLUS_ACCOUNT)
    asins = {str(x).strip().upper() for x in (state.get("asins") or []) if re.fullmatch(r"[A-Z0-9]{10}", str(x).strip().upper())}
    stored_ok = (
        state.get("account") == "desired_plus"
        and state.get("affiliate_tag") == AFFILIATE_TAG
        and len(asins) >= 100
        and len(asins) == int(state.get("unique_asin_count") or 0)
        and int(state.get("pin_count") or 0) == int(profile.get("pin_count") or 0)
        and int(state.get("board_count") or 0) == len(boards)
    )
    if stored_ok:
        log.info("DESIRED_PLUS_ASIN_SEED_VALID count=%s pins=%s boards=%s", len(asins), profile.get("pin_count"), len(boards))
        return asins
    log.warning("DESIRED_PLUS_LEDGER_STALE_REBUILDING_FROM_LIVE_BOARDS")
    live_asins, pin_ids = set(), set()
    for board in boards:
        cursor = None
        for _ in range(100):
            args = {"board_id": str(board["id"]), "page_size": 250}
            if cursor: args["bookmark"] = cursor
            page = await execute("PINTEREST_LIST_PINS", args, account_override=DESIRED_PLUS_ACCOUNT)
            pins = page.get("items") or []
            for pin in pins:
                pid = str(pin.get("id") or "")
                if pid: pin_ids.add(pid)
                asin = _asin_from_url(pin.get("link"))
                if asin: live_asins.add(asin)
            cursor = page.get("next_cursor") or page.get("bookmark")
            if not cursor: break
    expected = int(profile.get("pin_count") or 0)
    if len(pin_ids) != expected or len(live_asins) < 100:
        raise RuntimeError(f"DESIRED_PLUS_HISTORY_REBUILD_INCOMPLETE: pins={len(pin_ids)}/{expected}, ASINs={len(live_asins)}")
    return live_asins

async def load_global_state():
    default = {"schema_version": 1, "affiliate_tag": AFFILIATE_TAG, "seed_complete": False,
               "asins": {}, "reservations": {}, "updated_at": None}
    fid, state = await drive_state("pinterest_multi_global_asin_ledger_v1.json",
                                   "Global ASIN exclusion ledger for seven Pinterest niche accounts; includes read-only Desired Plus+ history.", default)
    if state.get("affiliate_tag") != AFFILIATE_TAG or not isinstance(state.get("asins"), dict):
        raise RuntimeError("GLOBAL_ASIN_LEDGER_IDENTITY_OR_SCHEMA_MISMATCH")
    if not state.get("seed_complete"):
        seed = await seed_desired_plus_asins()
        for asin in seed:
            state["asins"][asin] = {"owner": "desired_plus", "status": "published", "source": "existing_read_only_history"}
        state["seed_complete"] = True
        state["desired_plus_seed_count"] = len(seed)
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        await drive_write(fid, state)
    return fid, state

def _new_account_ledger():
    return {"schema_version": 1, "account": EXPECTED_USERNAME, "pinterest_user_id": EXPECTED_USER_ID,
            "connection_id": PIN_ACCOUNT, "niche": NICHE, "affiliate_tag": AFFILIATE_TAG,
            "asins": [], "blocked_asins": [], "pins": [], "visual_fingerprints": [],
            "published_by_day": {}, "created_at": datetime.now(timezone.utc).isoformat()}

async def init_worker_modules(board_id):
    import agent as agent_module
    import quality_patch
    quality_patch.install_identity(agent_module)
    from wire_board_org import apply_agent_wiring
    apply_agent_wiring(agent_module)
    import runtime_hardening
    runtime_hardening._direct_composio_execute = execute
    agent_module.run_composio_tool = execute
    agent_module._composio_transport_executor = execute
    runtime_hardening.install(agent_module)
    import provider_failover
    provider_failover.install(__import__("wire_board_org"), __import__("ai_quality_gate"))
    quality_patch.install_process_gate(agent_module)
    import publication_guard, image_priority, image_diversity_guard
    import image_quality
    from image_fingerprint import similarity, known_fingerprints, register_fingerprint
    from amazon_url import canonicalize_amazon_product_url, is_amazon_us_product_url, extract_asin_from_url
    import board_org, amazon_discovery, amazon_composio_discovery
    from models import JobStore, Job, JobStatus
    from pin_config import PINS_PER_PRODUCT as configured_pins
    if configured_pins != 2:
        raise RuntimeError(f"PIN_COUNT_POLICY_BLOCKED expected=2 actual={configured_pins}")
    publication_guard.install(agent_module)
    image_priority.install(agent_module)

    custom_key = "premium_" + re.sub(r"[^a-z0-9]+", "_", EXPECTED_USERNAME.lower()).strip("_")
    original_detect = board_org.detect_product_category
    def custom_detect(product):
        parts = []
        if isinstance(product, dict):
            for k in ("title", "name", "description", "category", "brand", "product_type"):
                v = product.get(k)
                if v: parts.append(str(v))
        text = " ".join(parts).lower()
        if any(term in text for term in ALLOWED_TERMS):
            return custom_key
        return original_detect(product)
    board_org.detect_product_category = custom_detect
    amazon_discovery.BOARD_CATEGORY_KEYS[BOARD_NAME] = custom_key
    amazon_discovery.BOARD_SEARCH_PROFILES[BOARD_NAME] = QUERIES
    amazon_discovery._BOARD_CATEGORY[BOARD_NAME] = os.environ.get("PIN_A_AMAZON_CATEGORY", "Electronics")
    amazon_composio_discovery.CATEGORY_QUERIES[os.environ.get("PIN_A_AMAZON_CATEGORY", "Electronics")] = QUERIES

    async def exact_gallery(product):
        asin = str(product.get("asin") or extract_asin_from_url(product.get("url") or product.get("affiliate_url") or "")).upper()
        if not re.fullmatch(r"[A-Z0-9]{10}", asin):
            return []
        if asin in GALLERY_CACHE:
            return [dict(x) for x in GALLERY_CACHE[asin]]
        endpoints = [f"https://www.amazon.com/gp/aw/d/{asin}", f"https://www.amazon.com/gp/product/{asin}", f"https://www.amazon.com/dp/{asin}"]
        agents = [
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 Chrome/140.0.0.0 Mobile Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36"
        ]
        page = None
        for endpoint in endpoints:
            for ua in agents:
                try:
                    r = await _HTTP.get(endpoint, headers={"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"})
                    if r.status_code < 400 and asin in r.text.upper():
                        page = r
                        break
                except Exception:
                    continue
            if page is not None: break
        if page is None:
            GALLERY_CACHE[asin] = []
            return []
        from bs4 import BeautifulSoup
        import urllib.parse
        soup = BeautifulSoup(page.text, "html.parser")
        # Verify the current price from this exact ASIN's Amazon US product page.
        price_nodes = soup.select(
            "#corePriceDisplay_desktop_feature_div .a-offscreen, "
            "#apex_desktop .a-offscreen, #priceblock_ourprice, "
            "#priceblock_dealprice, #priceblock_saleprice, .a-price .a-offscreen"
        )
        for price_node in price_nodes:
            price_text = price_node.get_text(" ", strip=True)
            price_match = re.search(r"\$?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", price_text)
            if price_match:
                try:
                    page_price = float(price_match.group(1).replace(",", ""))
                except Exception:
                    page_price = 0.0
                if page_price > 0:
                    product["price"] = page_price
                    product["price_source"] = "amazon_exact_asin_product_page"
                    break
        page_title = image_quality._extract_amazon_product_page_title(page.text)
        expected_title = str(product.get("name") or product.get("title") or "").strip()
        stop = {"the","and","for","with","from","this","that","new","best","amazon","product","pack","inch","in","of","to","a","an"}
        tok = lambda s: {t for t in re.findall(r"[a-z0-9]+", str(s).lower()) if len(t)>2 and t not in stop}
        et, at = tok(expected_title), tok(page_title)
        overlap = len(et & at) / max(1, min(len(et), len(at)))
        if not page_title or len(et) < 2 or overlap < 0.60:
            GALLERY_CACHE[asin] = []
            return []
        final = urllib.parse.urlparse(str(page.url))
        fm = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:/|$)", final.path, re.I)
        canon = soup.select_one('link[rel="canonical"]')
        cm = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:[/?]|$)", canon.get("href","") if canon else "", re.I)
        selected = soup.select_one("input#ASIN")
        if (final.hostname not in ("www.amazon.com","amazon.com") or not fm or fm.group(1).upper()!=asin
            or not cm or cm.group(1).upper()!=asin or not selected or selected.get("value","").upper()!=asin):
            GALLERY_CACHE[asin] = []
            return []
        urls, seen = [], set()
        def add_exact_gallery_url(value):
            u = str(value or "").strip().replace("\\u0026","&").replace("\\/","/")
            if u.startswith("//"): u = "https:" + u
            if not u.startswith("https://"): return
            p = urllib.parse.urlparse(u)
            if p.hostname not in ("m.media-amazon.com","images-na.ssl-images-amazon.com") or "/images/I/" not in p.path:
                return
            # Amazon mobile pages embed the exact ASIN's gallery in the
            # ib-low-res-alt-images a-state block. Upgrade 350px variants to
            # the same CDN image at 1500px; never synthesize another ASIN.
            u = re.sub(r"\._AC_UF\d+,\d+_QL\d+_", "._SL1500_", u)
            u = re.sub(r"\._AC_U[YS]\d+_", "._SL1500_", u)
            u = re.sub(r"\._AC_SL\d+_", "._SL1500_", u)
            u = re.sub(r"\._AC_UL\d+_", "._SL1500_", u)
            if u not in seen:
                seen.add(u); urls.append(u)
        def collect_gallery_urls(value):
            if isinstance(value, dict):
                for child in value.values(): collect_gallery_urls(child)
            elif isinstance(value, list):
                for child in value: collect_gallery_urls(child)
            elif isinstance(value, str) and "/images/I/" in value:
                add_exact_gallery_url(value)
        for state_node in soup.select('script[type="a-state"][data-a-state]'):
            try:
                state_meta = json.loads(state_node.get("data-a-state") or "{}")
                state_key = str(state_meta.get("key") or "")
                if state_key not in ("ib-low-res-alt-images","mobile-landing-image-data"):
                    continue
                state_data = json.loads(state_node.string or state_node.get_text())
                collect_gallery_urls(state_data)
            except Exception:
                continue
        # Desktop Amazon pages sometimes expose full-size URLs directly.
        for node in soup.select('#imageBlock [data-old-hires], #imageBlock_feature_div [data-old-hires], #main-image-container [data-old-hires]'):
            add_exact_gallery_url(node.get("data-old-hires"))
        candidates = [{"url":u,"provider":"amazon_exact_asin_gallery","source":f"https://www.amazon.com/dp/{asin}",
                       "source_url":f"https://www.amazon.com/dp/{asin}","asin":asin,
                       "identity_evidence":f"Exact Amazon US ASIN {asin}; page title verified",
                       "license":"Amazon product-page gallery; exact ASIN and title verified","original":True} for u in urls[:24]]
        validated = await image_quality.validate_many(candidates)
        # Require byte-valid fingerprints and reject human-visible near-duplicates.
        unique = []
        for c in validated:
            if not c.get("_fingerprint"):
                try:
                    checked = await image_quality.inspect_image_content(c.get("url",""))
                    if checked: c.update(checked)
                except Exception:
                    pass
            fp = c.get("_fingerprint")
            if not fp: continue
            if any(similarity(fp, x.get("_fingerprint")) >= 0.90 for x in unique):
                continue
            unique.append(c)
        GALLERY_CACHE[asin] = unique
        return [dict(x) for x in unique]

    GALLERY_CACHE = {}
    image_quality.search_amazon_product_images = exact_gallery
    image_priority._composio_image_search = (lambda *a, **k: asyncio.sleep(0, result=[]))
    wire = sys.modules.get("wire_board_org")
    if wire is None or not hasattr(wire, "choose_candidates"):
        raise RuntimeError("STRICT_IMAGE_DEDUP_HOOK_MISSING")
    image_globals = wire.choose_candidates.__globals__
    image_globals["search_amazon_product_images"] = exact_gallery
    image_globals["search_just_one_api_images"] = (lambda *a, **k: asyncio.sleep(0, result=[]))
    image_globals["search_amazon_asin_cdn_images"] = (lambda *a, **k: asyncio.sleep(0, result=[]))
    async def strict_remove(candidates, used_urls):
        history = known_fingerprints(limit=5000)
        selected, selected_fp = [], []
        used = {str(x) for x in used_urls}
        for candidate in candidates or []:
            u = str(candidate.get("url") or "")
            fp = candidate.get("_fingerprint")
            if not u or u in used or not fp:
                continue
            if any(similarity(fp, old) >= 0.985 for old in history):
                continue
            if any(similarity(fp, old) >= 0.90 for old in selected_fp):
                continue
            selected.append(candidate); selected_fp.append(fp)
        return selected
    image_globals["_remove_visual_duplicates"] = strict_remove
    # Existing image-diversity and AI review gates remain active. The patched
    # wire_board_org candidate filter above applies the stricter 0.90 pair threshold
    # and 0.985 historical exact-look threshold before a Pin can be published.
    image_diversity_guard.install(agent_module)

    async def fixed_board(product, job_store, job_id):
        live = await list_boards()
        match = next((b for b in live if str(b.get("id")) == str(board_id) and b.get("name") == BOARD_NAME), None)
        if not match:
            raise RuntimeError("TARGET_BOARD_MISSING_OR_CHANGED")
        return str(board_id)
    agent_module.select_or_create_board = fixed_board
    return agent_module, JobStore, Job, JobStatus, exact_gallery, similarity, register_fingerprint

async def main():
    await initialize()
    profile = await execute("PINTEREST_GET_PROFILE", {})
    username = str(profile.get("username") or "").lower()
    user_id = str(profile.get("id") or "")
    if username != EXPECTED_USERNAME.lower() or user_id != EXPECTED_USER_ID:
        raise RuntimeError(f"PIN_ACCOUNT_IDENTITY_MISMATCH expected={EXPECTED_USERNAME}/{EXPECTED_USER_ID} actual={username}/{user_id}")
    boards = await list_boards()
    existing = next((b for b in boards if str(b.get("name") or "").strip().lower() == BOARD_NAME.lower()), None)
    log.info("ACCOUNT_PREFLIGHT_PASS username=%s user_id=%s boards=%s pins=%s target_board=%s target_exists=%s dry_run=%s",
             username, user_id, len(boards), profile.get("pin_count"), BOARD_NAME, bool(existing), DRY_RUN)
    if DRY_RUN:
        print(json.dumps({"status":"preflight_pass","username":username,"user_id":user_id,"board_count":len(boards),
                          "pin_count":profile.get("pin_count"),"target_board":BOARD_NAME,"target_board_exists":bool(existing),
                          "planned_daily_products":5,"planned_daily_pins":10,"publish_enabled":False}))
        return
    if existing and str(existing.get("privacy") or "").upper() != "PUBLIC":
        raise RuntimeError("TARGET_BOARD_NOT_PUBLIC: refusing to publish to a secret/protected board.")
    if not existing:
        created = await execute("PINTEREST_CREATE_BOARD", {"name":BOARD_NAME,"privacy":"PUBLIC","description":BOARD_DESCRIPTION})
        board_id = str(created.get("id") or "")
        if not board_id:
            raise RuntimeError("BOARD_CREATE_UNCONFIRMED")
        boards = await list_boards()
        existing = next((b for b in boards if str(b.get("id")) == board_id and b.get("name") == BOARD_NAME), None)
        if not existing or str(existing.get("privacy") or "").upper() != "PUBLIC":
            raise RuntimeError("BOARD_CREATE_LIVE_VERIFICATION_FAILED")
    board_id = str(existing["id"])

    global_file_id, global_state = await load_global_state()
    ledger_name = f"pinterest_multi_ledger_{EXPECTED_USERNAME}_v1.json"
    queue_name = f"pinterest_multi_queue_{EXPECTED_USERNAME}_v1.json"
    account_default = _new_account_ledger()
    ledger_id, account_ledger = await drive_state(ledger_name, f"Independent publishing ledger for {EXPECTED_USERNAME} / {NICHE}.", account_default)
    if account_ledger.get("account") != EXPECTED_USERNAME or account_ledger.get("pinterest_user_id") != EXPECTED_USER_ID or account_ledger.get("affiliate_tag") != AFFILIATE_TAG:
        raise RuntimeError("ACCOUNT_LEDGER_IDENTITY_MISMATCH")
    queue_default = {"schema_version":1,"account":EXPECTED_USERNAME,"items":[],"updated_at":None}
    queue_id, queue = await drive_state(queue_name, f"Independent product queue for {EXPECTED_USERNAME} / {NICHE}.", queue_default)
    if queue.get("account") != EXPECTED_USERNAME:
        raise RuntimeError("ACCOUNT_QUEUE_IDENTITY_MISMATCH")

    # Restore the durable visual fingerprint history into this account's isolated SQLite store.
    from image_fingerprint import register_fingerprint
    for item in account_ledger.get("visual_fingerprints", [])[-5000:]:
        if isinstance(item, dict) and item.get("fingerprint"):
            register_fingerprint(item["fingerprint"], pin_id=item.get("pin_id",""), job_id=item.get("job_id",""), asin=item.get("asin",""))

    agent_module, JobStore, Job, JobStatus, exact_gallery, similarity, register_fingerprint = await init_worker_modules(board_id)
    import board_org, amazon_discovery, amazon_composio_discovery
    custom_key = "premium_" + re.sub(r"[^a-z0-9]+", "_", EXPECTED_USERNAME.lower()).strip("_")
    original_all = __import__("published_registry").registry.all_published_asins
    def all_published():
        return set(original_all()) | set(global_state.get("asins",{}).keys()) | {str(x).upper() for x in account_ledger.get("blocked_asins",[])}
    __import__("published_registry").registry.all_published_asins = all_published
    from amazon_url import canonicalize_amazon_product_url, is_amazon_us_product_url, extract_asin_from_url
    from amazon_discovery import discover_for_board

    # Recover today's published count from the persistent account ledger.
    day = datetime.now(ZoneInfo("Asia/Kathmandu")).date().isoformat()
    day_asins = set(account_ledger.get("published_by_day",{}).get(day,[]))
    if len(day_asins) >= DAILY_TARGET:
        print(json.dumps({"status":"already_complete_today","username":username,"products":len(day_asins),"pins":2*len(day_asins)}))
        return

    job_store = JobStore()
    successes, rejected, failures = [], [], []
    excluded = set(global_state.get("asins",{}).keys()) | set(account_ledger.get("asins",[])) | set(account_ledger.get("blocked_asins",[]))
    needed = DAILY_TARGET - len(day_asins)
    for slot in range(needed):
        candidate = None
        for attempt in range(20):
            found = await discover_for_board(BOARD_NAME, exclude_asins=excluded)
            if not found:
                break
            asin = str(found.get("asin") or "").upper()
            title = str(found.get("title") or found.get("name") or "").strip()
            if not re.fullmatch(r"[A-Z0-9]{10}", asin) or len(title) < 20 or asin in excluded:
                if asin: excluded.add(asin)
                continue
            low = title.lower()
            condition = str(found.get("condition") or "").upper()
            non_new_terms = ("renewed","refurbished","pre-owned","used","open box")
            if condition in {"REFURBISHED","USED","OPEN_BOX"} or any(term in low for term in non_new_terms):
                excluded.add(asin); rejected.append({"asin":asin,"reason":"non_new_or_refurbished_condition","condition":condition,"title":title[:160]}); continue
            if not any(term in low for term in ALLOWED_TERMS):
                excluded.add(asin); rejected.append({"asin":asin,"reason":"niche_term_mismatch","title":title[:160]}); continue
            price = found.get("price")
            try: price = float(price) if price not in (None,"") else 0.0
            except Exception: price = 0.0
            if price > 0 and price < MIN_PRICE:
                excluded.add(asin); rejected.append({"asin":asin,"reason":"below_premium_price_floor","price":price,"minimum":MIN_PRICE}); continue
            raw_url = found.get("affiliate_url") or found.get("product_url") or found.get("url") or ""
            url = canonicalize_amazon_product_url(raw_url, tag=AFFILIATE_TAG)
            if not is_amazon_us_product_url(url) or extract_asin_from_url(url) != asin or f"tag={AFFILIATE_TAG}" not in url:
                excluded.add(asin); rejected.append({"asin":asin,"reason":"invalid_affiliate_destination"}); continue
            candidate = dict(found, asin=asin, title=title, name=title, url=url, affiliate_url=url, product_url=url)
            break
        if not candidate:
            failures.append({"slot":slot+1,"reason":"no_valid_niche_product_found"})
            break

        asin, url = candidate["asin"], candidate["url"]
        # Reserve globally and locally BEFORE any non-idempotent Pin creation.
        reservation = {"owner":EXPECTED_USERNAME,"status":"reserved","day":day,"niche":NICHE,"created_at":datetime.now(timezone.utc).isoformat()}
        global_state.setdefault("asins",{})[asin] = reservation
        global_state.setdefault("reservations",{})[asin] = reservation
        queue_item = {"asin":asin,"title":candidate["title"],"url":url,"day":day,"status":"reserved","slot":slot+1,"created_at":datetime.now(timezone.utc).isoformat()}
        queue.setdefault("items",[]).append(queue_item)
        queue["items"] = queue["items"][-500:]
        queue["updated_at"] = datetime.now(timezone.utc).isoformat()
        await drive_write(global_file_id, global_state)
        await drive_write(queue_id, queue)

        # Preflight the exact ASIN's own Amazon gallery and reject visually similar variants.
        gallery = await exact_gallery(candidate)
        try:
            verified_price = float(candidate.get("price") or 0)
        except Exception:
            verified_price = 0.0
        if verified_price <= 0 or verified_price < MIN_PRICE:
            queue_item.update({"status":"blocked_price_verification","price":verified_price,
                               "minimum_price":MIN_PRICE,"reason":"exact_asin_price_missing_or_below_floor"})
            account_ledger.setdefault("blocked_asins",[]).append(asin)
            global_state["asins"][asin] = {"owner":EXPECTED_USERNAME,"status":"blocked_price_verification","day":day,"price":verified_price}
            global_state["reservations"].pop(asin,None)
            await drive_write(global_file_id,global_state); await drive_write(queue_id,queue); await drive_write(ledger_id,account_ledger)
            excluded.add(asin); rejected.append({"asin":asin,"reason":"price_unverified_or_below_floor","price":verified_price,"minimum":MIN_PRICE})
            continue
        distinct = []
        for image in gallery:
            fp = image.get("_fingerprint")
            if fp and not any(similarity(fp, old.get("_fingerprint")) >= 0.90 for old in distinct):
                distinct.append(image)
        if len(distinct) < 2:
            queue_item.update({"status":"blocked_image_pair","reason":"fewer_than_two_visually_distinct_exact_asin_images"})
            account_ledger.setdefault("blocked_asins",[]).append(asin)
            global_state["asins"][asin] = {"owner":EXPECTED_USERNAME,"status":"blocked_image_pair","day":day}
            global_state["reservations"].pop(asin,None)
            await drive_write(global_file_id,global_state); await drive_write(queue_id,queue); await drive_write(ledger_id,account_ledger)
            excluded.add(asin); rejected.append({"asin":asin,"reason":"no_two_distinct_images"})
            continue

        job_id = str(uuid.uuid4())
        job = Job(job_id=job_id, url=url, status=JobStatus.QUEUED,
                  progress="Premium multi-account 2-Pin workflow",
                  target_board_id=board_id, target_board_name=BOARD_NAME)
        job_store.save(job)
        try:
            result = await agent_module.process_pinterest_job(job_id, url, job_store)
            pins = result.get("pins") or []
            valid = []
            for pin in pins:
                link = str(pin.get("destination_url") or pin.get("link") or "")
                pin_asin = extract_asin_from_url(link)
                if (pin.get("verified") is True and pin.get("post_publish_image_validation") is True
                    and pin.get("visual_fingerprint_registered") is True
                    and str(pin.get("board_id") or board_id) == board_id and pin_asin == asin
                    and f"tag={AFFILIATE_TAG}" in link and pin.get("pin_id")):
                    valid.append(pin)
            pin_ids = [str(x.get("pin_id")) for x in valid]
            if int(result.get("pins_published") or 0) != 2 or int(result.get("verified_pins") or len(valid)) != 2 or len(valid) != 2 or len(set(pin_ids)) != 2:
                raise RuntimeError(f"TWO_PIN_VERIFICATION_FAILED published={result.get('pins_published')} verified={result.get('verified_pins')} valid={len(valid)}")
            fps = getattr(agent_module, "_pin_image_fingerprints", {}).get(job_id, [])
            if len(fps) < 2:
                raise RuntimeError("PUBLISHED_IMAGE_FINGERPRINTS_MISSING")
            fps = fps[-2:]
            if similarity(fps[0],fps[1]) >= 0.90:
                raise RuntimeError("PUBLISHED_IMAGE_PAIR_NOT_VISUALLY_DISTINCT")
            record = {"asin":asin,"title":candidate["title"],"url":url,"price":verified_price,
                      "price_source":candidate.get("price_source") or candidate.get("source"),
                      "condition":candidate.get("condition") or "UNKNOWN","day":day,"pin_ids":pin_ids,
                      "pin_urls":[x.get("pin_url") for x in valid],"board_id":board_id,
                      "images":[{"provider":x.get("image_provider"),"image_id":x.get("image_id")} for x in valid],
                      "status":"published","verified_at":datetime.now(timezone.utc).isoformat()}
            account_ledger.setdefault("asins",[]).append(asin)
            account_ledger.setdefault("pins",[]).extend([{"pin_id":x.get("pin_id"),"asin":asin,"url":url,"board_id":board_id,"day":day} for x in valid])
            account_ledger.setdefault("published_by_day",{}).setdefault(day,[]).append(asin)
            account_ledger.setdefault("visual_fingerprints",[]).extend([{"fingerprint":fp,"asin":asin,"job_id":job_id,"pin_id":pin_ids[i]} for i,fp in enumerate(fps)])
            account_ledger["visual_fingerprints"] = account_ledger["visual_fingerprints"][-5000:]
            account_ledger["updated_at"] = datetime.now(timezone.utc).isoformat()
            global_state["asins"][asin] = {"owner":EXPECTED_USERNAME,"status":"published","day":day,"pin_ids":pin_ids}
            global_state["reservations"].pop(asin,None)
            queue_item.update({"status":"published","pin_ids":pin_ids,"verified_at":record["verified_at"]})
            await drive_write(ledger_id,account_ledger)
            await drive_write(global_file_id,global_state)
            await drive_write(queue_id,queue)
            successes.append(record)
            excluded.add(asin)
            log.info("PRODUCT_PUBLISHED account=%s asin=%s pins=%s",EXPECTED_USERNAME,asin,pin_ids)
        except Exception as exc:
            # A failed or ambiguous publish remains reserved. Never auto-retry a non-idempotent Pin create.
            queue_item.update({"status":"needs_manual_reconciliation","error":str(exc)[:500]})
            account_ledger.setdefault("blocked_asins",[]).append(asin)
            global_state["asins"][asin] = {"owner":EXPECTED_USERNAME,"status":"needs_manual_reconciliation","day":day}
            global_state["reservations"][asin] = global_state["asins"][asin]
            await drive_write(ledger_id,account_ledger)
            await drive_write(global_file_id,global_state)
            await drive_write(queue_id,queue)
            failures.append({"asin":asin,"error":str(exc)[:500]})
            excluded.add(asin)
        if slot + 1 < needed:
            await asyncio.sleep(int(os.environ.get("PIN_A_PRODUCT_GAP_SEC","300")))

    summary = {"status":"complete" if len(day_asins)+len(successes)>=DAILY_TARGET else "partial",
               "username":EXPECTED_USERNAME,"niche":NICHE,"day":day,"board_name":BOARD_NAME,"board_id":board_id,
               "products_published_today":len(day_asins)+len(successes),"daily_target":DAILY_TARGET,
               "pins_published_today":2*(len(day_asins)+len(successes)),"successes":successes,"rejected":rejected,"failures":failures}
    out = STATE_DIR / "run_summary.json"
    out.write_text(json.dumps(summary,ensure_ascii=False,indent=2,default=str),encoding="utf-8")
    print(json.dumps(summary,ensure_ascii=False,default=str))
    await _HTTP.aclose()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        log.exception("ACCOUNT_WORKER_FAILED")
        print(json.dumps({"status":"failed","username":EXPECTED_USERNAME,"error":str(exc)[:1000]}))
        raise
