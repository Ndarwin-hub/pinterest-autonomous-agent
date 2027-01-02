#!/usr/bin/env python3
"""Run seven isolated Pinterest niche workers in a deterministic daily sequence."""
import os, sys, json, time, subprocess
from pathlib import Path
from kaggle_secrets import UserSecretsClient

ROOT = Path(__file__).resolve().parent
WORKER = ROOT / "multi_account_worker.py"
STATE_ROOT = Path("/kaggle/working/pinterest_premium_multi_state")
DAILY_PRODUCTS_PER_ACCOUNT = 5
PINS_PER_PRODUCT = 2
AFFILIATE_TAG = "desiredplus-20"

# Keep the first execution read-only. Change to False only after profile branding and
# board setup are ready; the worker then creates one niche board and publishes.
DRY_RUN = True
PRODUCT_GAP_SECONDS = 300
ACCOUNT_GAP_SECONDS = 30
AMAZON_SEARCH_DELAY_SECONDS = 3

ACCOUNTS = [
 {"username":"ndarwinyy","connection_id":"pinterest_sinico-jake","user_id":"281052970405177071","niche":"Premium Technology",
  "board":"Premium Technology & AI Workstations","category":"Computers & Accessories","min_price":200,
  "description":"Premium computers, AI workstations, latest-generation PCs, professional monitors and advanced productivity technology.",
  "queries":["new AI workstation desktop PC","latest high-end laptop workstation","new professional GPU graphics card","latest 4K OLED computer monitor","premium desktop workstation computer","new AI PC workstation"],
  "terms":["workstation","desktop","laptop","gpu","graphics card","ai pc","monitor","oled","processor","computer","pc components","graphics processing","cpu","ssd","ram"]},
 {"username":"ahealeralchemist","connection_id":"pinterest_haired-blasia","user_id":"218706263063726203","niche":"Generators & Home Energy Independence",
  "board":"Generators & Home Energy Independence","category":"Tools & Home Improvement","min_price":300,
  "description":"Premium standby generators, inverter generators, solar generators, home battery backup and energy independence systems.",
  "queries":["new whole house standby generator","premium inverter portable generator","solar generator power station","home battery backup system","portable power station with solar panels","whole home backup power system"],
  "terms":["generator","power station","inverter","solar generator","battery backup","home battery","backup power","solar panel","standby power","portable power"]},
 {"username":"phonemessage01","connection_id":"pinterest_duiker-lithe","user_id":"240942786223961865","niche":"Luxury Beauty",
  "board":"Luxury Beauty & Skincare","category":"Beauty","min_price":50,
  "description":"Curated luxury skincare, premium beauty devices, high-end personal care, fragrance and beauty essentials.",
  "queries":["luxury beauty skincare set","premium facial beauty device","luxury LED skincare mask","premium skincare routine set","luxury perfume fragrance gift set","high end facial cleansing device"],
  "terms":["skincare","skin care","serum","luxury beauty","facial","beauty device","led mask","perfume","fragrance","cosmetic","makeup","skin treatment","beauty tool"]},
 {"username":"tankabdrniroula","connection_id":"pinterest_philip-sheva","user_id":"236016974131467502","niche":"Premium Home Entertainment, Gym & Recovery",
  "board":"Premium Entertainment, Gym & Recovery","category":"Electronics","min_price":150,
  "description":"Premium home theaters, OLED televisions, projectors, sound systems, home gym equipment and recovery technology.",
  "queries":["premium OLED television home theater","new 4K laser projector home cinema","premium surround sound speaker system","commercial quality home gym equipment","premium treadmill rowing machine","advanced fitness recovery equipment"],
  "terms":["television","tv","projector","home theater","surround sound","soundbar","speaker","treadmill","rowing machine","home gym","gym equipment","recovery","massage gun","fitness machine","exercise bike"]},
 {"username":"xnext224","connection_id":"pinterest_baston-lam","user_id":"270075446313562000","niche":"Luxury Furniture & Interior Design",
  "board":"Luxury Furniture & Interior Design","category":"Home & Kitchen","min_price":250,
  "description":"Luxury sofas, designer furniture, premium mattresses, bedroom sets, statement lighting and refined interior design.",
  "queries":["luxury designer sofa sectional","premium bedroom furniture set","luxury mattress adjustable bed","designer dining table set","premium modern chandelier lighting","luxury living room furniture"],
  "terms":["sofa","sectional","couch","furniture","bed","mattress","dining table","chandelier","lighting","designer","interior","cabinet","luxury","bedroom set"]},
 {"username":"creatorsearchinsightofficial","connection_id":"pinterest_serer-timbo","user_id":"286471363706805867","niche":"Premium Kitchen & Outdoor Living",
  "board":"Premium Kitchen & Outdoor Living","category":"Home & Kitchen","min_price":100,
  "description":"Premium kitchen appliances, espresso machines, luxury cookware, outdoor kitchens, grills and elevated outdoor living.",
  "queries":["premium espresso coffee machine","luxury kitchen appliances","built in outdoor kitchen grill","premium outdoor grill smoker","luxury patio furniture outdoor living","premium pizza oven outdoor kitchen"],
  "terms":["espresso","coffee machine","refrigerator","oven","range","cookware","kitchen appliance","grill","smoker","outdoor kitchen","patio","outdoor living","pizza oven","dishwasher"]},
 {"username":"sorasongyy","connection_id":"pinterest_varuna-plus","user_id":"232076324457577147","niche":"Luxury Health & Comfort",
  "board":"Luxury Health & Comfort","category":"Health & Household","min_price":100,
  "description":"Luxury massage chairs, heated recliners, foot and leg massagers, ergonomic comfort and premium home wellness appliances.",
  "queries":["luxury full body massage chair","premium foot and leg massager","heated massage recliner chair","premium back neck massager","luxury adjustable comfort bed","high end home wellness appliance"],
  "terms":["massage chair","foot massager","leg massager","back massager","neck massager","heated recliner","adjustable bed","ergonomic","comfort","foot spa","massage","wellness appliance","air purifier","humidifier"]}
]

def raw_secret(*names):
    client = UserSecretsClient()
    for name in names:
        try:
            value = str(client.get_secret(name) or "").strip()
            if value:
                return value
        except Exception:
            pass
    return ""

def secret_with_name(*names):
    for name in names:
        value = raw_secret(name)
        if value.startswith(("ck_", "ak_")):
            return value, name
    return "", ""

# Prefer the For You consumer key when both key types exist. A Platform key is
# accepted through its separate x-api-key transport and remains account-scoped.
api_key, api_key_secret_name = secret_with_name(
    "COMPOSIO_FOR_YOU_API_KEY","COMPOSIO_CONSUMER_API_KEY",
    "composio_for_you_api_key","composio_consumer_api_key",
    "COMPOSIO_CONNECT_API_KEY","composio_connect_api_key",
    "composio_kaggel_api_key","COMPOSIO_KAGGLE_API_KEY",
    "COMPOSIO_API_KEY","composio_api_key","COMPOSIO_API_KEY_1","COMPOSIO_KEY"
)
print("COMPOSIO_SECRET_NAME", api_key_secret_name or "NOT_FOUND")
if not api_key.startswith(("ck_", "ak_")):
    raise RuntimeError("COMPOSIO_CREDENTIAL_REQUIRED: attach the Composio For You consumer key (ck_) or project API key (ak_) in Kaggle Secrets.")
print("COMPOSIO_AUTH_MODE", "For You Connect" if api_key.startswith("ck_") else "Platform API")

amazon_client_id = raw_secret("AMAZON_CLIENT_ID","amazon_client_id")
amazon_client_secret = raw_secret("AMAZON_CLIENT_SECRET","amazon_client_secret")
amazon_partner_tag = raw_secret("AMAZON_PARTNER_TAG","amazon_partner_tag") or AFFILIATE_TAG
enable_just_one_api = raw_secret("PIN_A_ENABLE_JUST_ONE_API","pin_a_enable_just_one_api").lower() in {"1","true","yes"}
print("AMAZON_CREATORS_API_CREDENTIALS", bool(amazon_client_id and amazon_client_secret))
print("JUST_ONE_API_ENABLED", enable_just_one_api)
drive_account = secret("COMPOSIO_GOOGLEDRIVE_ACCOUNT_ID") or "googledrive_keck-oer"
just_one_api = secret("COMPOSIO_JUST_ONE_API_ACCOUNT_ID") or "just_one_api_ootype-offset"
github_account = secret("COMPOSIO_GITHUB_ACCOUNT_ID") or "github_most-groose"
github_owner = "Ndarwin-hub"
github_repo = "pinterest-autonomous-agent"
github_branch = "pinterest-multi-account-data"
desired_plus_state = secret("PINTEREST_STATE_FILE_ID") or "11I1b6ZAdGKMgcBnWlgN3dj0dhE15y79o"

STATE_ROOT.mkdir(parents=True, exist_ok=True)
summaries = []
for index, cfg in enumerate(ACCOUNTS, 1):
    account_state = STATE_ROOT / cfg["username"]
    account_state.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update({
        "PIN_A_REPO_DIR":str(ROOT),
        "ACCOUNT_STATE_DIR":str(account_state),
        "COMPOSIO_API_KEY":api_key,
        "COMPOSIO_GOOGLEDRIVE_ACCOUNT_ID":drive_account,
        "COMPOSIO_JUST_ONE_API_ACCOUNT_ID":just_one_api,
        "COMPOSIO_GITHUB_ACCOUNT_ID":github_account,
        "AMAZON_CLIENT_ID":amazon_client_id,
        "AMAZON_CLIENT_SECRET":amazon_client_secret,
        "AMAZON_PARTNER_TAG":amazon_partner_tag,
        "AMAZON_MARKETPLACE":"www.amazon.com",
        "PIN_A_DISABLE_COMPOSIO_AMAZON":"0" if enable_just_one_api else "1",
        "PIN_A_GITHUB_OWNER":github_owner,
        "PIN_A_GITHUB_REPO":github_repo,
        "PIN_A_GITHUB_BRANCH":github_branch,
        "COMPOSIO_PINTEREST_ACCOUNT_ID":cfg["connection_id"],
        "DESIRED_PLUS_STATE_FILE_ID":desired_plus_state,
        "EXPECTED_PIN_USERNAME":cfg["username"],
        "EXPECTED_PIN_USER_ID":cfg["user_id"],
        "PIN_A_NICHE":cfg["niche"],
        "PIN_A_BOARD_NAME":cfg["board"],
        "PIN_A_BOARD_DESCRIPTION":cfg["description"],
        "PIN_A_SEARCH_QUERIES":json.dumps(cfg["queries"]),
        "PIN_A_ALLOWED_TERMS":json.dumps(cfg["terms"]),
        "PIN_A_MIN_PRICE":str(cfg["min_price"]),
        "PIN_A_AMAZON_CATEGORY":cfg["category"],
        "PIN_A_DRY_RUN":"true" if DRY_RUN else "false",
        "PIN_A_PRODUCT_GAP_SEC":str(PRODUCT_GAP_SECONDS),
        "PIN_A_AMAZON_SEARCH_DELAY_SEC":str(AMAZON_SEARCH_DELAY_SECONDS),
        "PIN_A_VENV_PYTHON":str(ROOT / ".venv" / "bin" / "python")
    })
    print("\n" + "="*68)
    print(f"ACCOUNT {index}/7: {cfg['username']} — {cfg['niche']}")
    try:
        worker_python = env.get("PIN_A_VENV_PYTHON", sys.executable)
        proc = subprocess.run([worker_python,str(WORKER)],env=env,stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,text=True,timeout=1800)
        print(proc.stdout[-8000:])
        parsed = None
        for line in reversed(proc.stdout.splitlines()):
            try:
                obj = json.loads(line)
                if isinstance(obj,dict) and obj.get("username") == cfg["username"]:
                    parsed = obj
                    break
            except Exception:
                pass
        if proc.returncode:
            summaries.append({"username":cfg["username"],"status":"failed","exit_code":proc.returncode,
                              "output_tail":proc.stdout[-1800:]})
        else:
            summaries.append(parsed or {"username":cfg["username"],"status":"preflight_completed"})
    except Exception as exc:
        summaries.append({"username":cfg["username"],"status":"failed","error":str(exc)[:800]})
    if index < len(ACCOUNTS):
        time.sleep(ACCOUNT_GAP_SECONDS)

summary = {"mode":"DRY_RUN_PREFLIGHT" if DRY_RUN else "PUBLISH",
           "accounts":summaries,"accounts_total":len(ACCOUNTS),
           "daily_product_target":len(ACCOUNTS)*DAILY_PRODUCTS_PER_ACCOUNT,
           "daily_pin_target":len(ACCOUNTS)*DAILY_PRODUCTS_PER_ACCOUNT*PINS_PER_PRODUCT,
           "affiliate_tag":AFFILIATE_TAG,"desired_plus_modified":False}
out = Path("/kaggle/working/pinterest_premium_multi_account_summary.json")
out.write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
print("\nFINAL_MULTI_ACCOUNT_SUMMARY")
print(json.dumps(summary,ensure_ascii=False,indent=2))
