"""Autonomous Pinterest Agent - Railway service.
The existing /submit URL workflow is unchanged in routing; its shared product workflow now targets two Pins, and Amazon automation remains additive.
"""
import os,uuid,re,logging,asyncio,hmac,json
from datetime import datetime,timezone
from typing import Optional,Dict,Any,List
from contextlib import asynccontextmanager
from fastapi import FastAPI,BackgroundTasks,HTTPException,Header,Depends,Request
from fastapi.responses import StreamingResponse
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel,Field
from dotenv import load_dotenv
import jwt
from jwt import PyJWKClient
load_dotenv()
BUILD_REVISION=os.getenv("RAILWAY_GIT_COMMIT_SHA","unknown").strip()[:12]
IMAGE_POLICY_REVISION="exact_asin_amazon_gallery_only_fail_closed_v2"
import agent as agent_module
import quality_patch
QUALITY_PATCH_VERSION=quality_patch.install_identity(agent_module)
from wire_board_org import apply_agent_wiring
from quota import quota
from mcp_bridge import router as mcp_router,MCP_PATH,register_custom_mcp_with_retry
apply_agent_wiring(agent_module)
import runtime_hardening
runtime_hardening.install(agent_module)
import provider_failover
provider_failover.install(__import__("wire_board_org"),__import__("ai_quality_gate"))
quality_patch.install_process_gate(agent_module)
from agent import process_pinterest_job
from models import JobStore,JobStatus,Job
from published_registry import registry,extract_asin
from amazon_client import amazon_credentials_present
from batch_submit import prepare_batch_items, MAX_BATCH, validate_and_canonicalize
from pin_n_discovery import discover_pin_n_products
from pin_config import PINS_PER_PRODUCT
from amazon_discovery import is_dormant as amazon_discovery_dormant
from amazon_scheduler import amazon_scheduler,SCHEDULER_MODE
from amazon_boards import REQUIRED_PRIMARY_SLOTS,BOARD_SCOPES
from daily_ledger import ledger as daily_ledger,BATCH_SIZE
from video_fallback import pair_status,on_pinterest_batch_start
import publication_guard
import image_priority
import image_diversity_guard
publication_guard.install(agent_module)
# Railway canonical image selector: hard integrity/diversity gate wraps it below.
image_priority.install(agent_module)
image_diversity_guard.install(agent_module)
logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
VIDEO_BRIDGE_SECRET=os.getenv("VIDEO_BRIDGE_SECRET","").strip();PIN_N_REQUEST_DIR=os.getenv("PIN_N_REQUEST_DIR",os.path.join(os.getenv("DATA_DIR","/data" if os.path.exists("/data") else "/tmp"),"pin_n_requests"))
logger=logging.getLogger("pinterest-agent");_pin_n_tasks:Dict[str,asyncio.Task]={};job_store=JobStore();_enqueue_lock=asyncio.Lock();API_SECRET=os.getenv("API_SECRET","").strip();AMAZON_BATCH_SECRET=os.getenv("AMAZON_BATCH_SECRET","").strip();CLOUDFLARE_WAKE_SECRET=os.getenv("CLOUDFLARE_WAKE_SECRET","").strip();GITHUB_REPO="Ndarwin-hub/pinterest-autonomous-agent";GITHUB_ISSUER="https://token.actions.githubusercontent.com";CLOUDFLARE_TZ="Asia/Kathmandu";CLOUDFLARE_WINDOW_START_MIN=6*60;CLOUDFLARE_WINDOW_END_MIN=14*60;PIN_A_EXECUTOR=os.getenv("PIN_A_EXECUTOR","web").strip().lower();PIN_A_WORKER_SECRET=os.getenv("PIN_A_WORKER_SECRET","").strip();
def cloudflare_wake_allowed(now=None):
 from zoneinfo import ZoneInfo
 local=(now or datetime.now(timezone.utc)).astimezone(ZoneInfo(CLOUDFLARE_TZ))
 minute=local.hour*60+local.minute
 return CLOUDFLARE_WINDOW_START_MIN<=minute<CLOUDFLARE_WINDOW_END_MIN,local
GITHUB_AUDIENCE=f"https://github.com/{GITHUB_REPO}";_jwks=PyJWKClient("https://token.actions.githubusercontent.com/.well-known/jwks",cache_keys=True)
def verify_secret(x_api_secret:Optional[str]=Header(None)):
 if API_SECRET and x_api_secret!=API_SECRET:raise HTTPException(status_code=401,detail="Invalid or missing API secret")
 return True
def verify_manual_oidc(authorization:Optional[str]=Header(None)):
 if not authorization or not authorization.startswith("Bearer "):raise HTTPException(status_code=401,detail="Missing scheduler authentication")
 token=authorization.split(" ",1)[1].strip()
 try:
  key=_jwks.get_signing_key_from_jwt(token).key;claims=jwt.decode(token,key,algorithms=["RS256"],issuer=GITHUB_ISSUER,audience=GITHUB_AUDIENCE,options={"require":["iss","sub","aud","exp","repository"]})
  if claims.get("repository")!=GITHUB_REPO or claims.get("ref")!="refs/heads/main" or claims.get("event_name") not in ("push","workflow_dispatch","schedule"):raise ValueError("OIDC claims not authorized")
  return True
 except Exception as e:logger.warning("GitHub OIDC manual-submit authentication failed: %s",type(e).__name__);raise HTTPException(status_code=401,detail="Invalid scheduler identity")

def verify_batch_secret(authorization:Optional[str]=Header(None),x_scheduler_secret:Optional[str]=Header(None,alias="X-Scheduler-Secret")):
 if x_scheduler_secret and ((AMAZON_BATCH_SECRET and hmac.compare_digest(x_scheduler_secret,AMAZON_BATCH_SECRET)) or (API_SECRET and hmac.compare_digest(x_scheduler_secret,API_SECRET)) or (CLOUDFLARE_WAKE_SECRET and hmac.compare_digest(x_scheduler_secret,CLOUDFLARE_WAKE_SECRET))):return True
 if not authorization or not authorization.startswith("Bearer "):raise HTTPException(status_code=401,detail="Missing scheduler authentication")
 token=authorization.split(" ",1)[1].strip()
 try:
  key=_jwks.get_signing_key_from_jwt(token).key;claims=jwt.decode(token,key,algorithms=["RS256"],issuer=GITHUB_ISSUER,audience=GITHUB_AUDIENCE,options={"require":["iss","sub","aud","exp","repository"]})
  if claims.get("repository")!=GITHUB_REPO or claims.get("ref")!="refs/heads/main" or claims.get("event_name") not in ("schedule","workflow_dispatch","repository_dispatch"):raise ValueError("OIDC claims not authorized")
  return True
 except Exception as e:logger.warning("GitHub OIDC scheduler authentication failed: %s",type(e).__name__);raise HTTPException(status_code=401,detail="Invalid scheduler identity")
def _store_pin_n_title_evidence(title_by_asin:Dict[str,Any]):
 path=os.path.join(PIN_N_REQUEST_DIR,"title_evidence.json")
 try:
  os.makedirs(PIN_N_REQUEST_DIR,exist_ok=True)
  existing={}
  try:
   with open(path,encoding="utf-8") as f: existing=json.load(f)
  except Exception: pass
  for asin,title in title_by_asin.items():
   if asin and title and not _is_generic_pin_n_title(title): existing[asin.upper()]={"title":str(title)[:300],"updated_at":datetime.now(timezone.utc).isoformat()}
  tmp=path+".tmp"
  with open(tmp,"w",encoding="utf-8") as f: json.dump(existing,f,separators=(",",":"))
  os.replace(tmp,path)
 except Exception as e:
  logger.warning("Pin N title evidence persistence skipped: %s",e)

def _is_generic_pin_n_title(title:Any)->bool:
 v=str(title or "").strip().lower()
 return (not v) or bool(re.fullmatch(r"amazon(?:\.com)?\s+product\s+[a-z0-9]{10}",v)) or v in {"amazon","amazon.com","product","unknown","unknown product"}

def extract_url(text:str)->str:
 text=(text or "").strip();m=re.search(r"https?://\S+",text)
 if m:return m.group(0).rstrip(").,]',\"")
 if text.startswith("http"):return text
 raise ValueError("No valid http(s) URL found")
async def _pin_a_request_worker():
    """Non-blocking durable Pin A dispatcher.

    The queue request only wakes/coalesces the daily session. It never waits for
    the multi-hour session itself, so duplicate GitHub/Railway/Cloudflare wakes
    cannot starve later requests. The daily scheduler remains the single owner
    of the day's 10-batch execution.
    """
    recovered=daily_ledger.recover_pin_a_requests()
    if recovered:
        logger.warning("Recovered %s interrupted Pin A request(s) after process restart.",recovered)
    while True:
        req=None
        try:
            req=daily_ledger.claim_next_pin_a_request()
            if not req:
                await asyncio.sleep(5)
                continue
            request_id=req["request_id"]; day=req["day"]
            logger.info("Pin A durable request claimed request_id=%s source=%s day=%s",request_id,req["source"],day)
            result=await amazon_scheduler.start_daily_session(
                app.state.amazon_enqueue,app.state.amazon_list_boards,
                app.state.amazon_wait_job,trigger_batch=1
            )
            logger.info("Pin A durable request dispatch result request_id=%s result=%s",request_id,result)
            status=str(result.get("status") or "")
            if status=="ignored":
                daily_ledger.finish_pin_a_request(request_id,"failed",str(result.get("reason") or "scheduler_ignored"))
            elif status in ("session_started","already_running","already_completed"):
                # A request is satisfied once it successfully wakes, joins, or
                # observes the authoritative daily session. It must not remain
                # queued until that session completes.
                daily_ledger.finish_pin_a_request(request_id,"completed")
            else:
                daily_ledger.finish_pin_a_request(request_id,"pending",f"dispatch returned {status or 'unknown'}")
            # Immediately drain duplicate pending wakes without waiting for the
            # daily session. This is intentional request coalescing.
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Pin A durable dispatcher error request_id=%s: %s",((req or {}).get("request_id")),exc)
            if req:
                daily_ledger.finish_pin_a_request(req["request_id"],"pending",str(exc)[:1000])
            await asyncio.sleep(5)

async def _daily_final_report_worker():
    """Railway-owned daily report trigger; GitHub remains only a backup trigger.
    Sends once after 14:00 Nepal time and retries failed Gmail delivery.
    """
    from zoneinfo import ZoneInfo
    from amazon_alerts import notify_daily_final_status
    while True:
        try:
            now=datetime.now(timezone.utc).astimezone(ZoneInfo(CLOUDFLARE_TZ))
            if now.hour < 14:
                minutes_until_14=(13-now.hour)*60+(60-now.minute)
                await asyncio.sleep(max(30,min(3600,minutes_until_14*60)))
                continue
            day=now.date().isoformat()
            ok=await notify_daily_final_status(day)
            if ok:
                logger.info("Railway daily final report check complete for %s",day)
                await asyncio.sleep(3600)
            else:
                logger.warning("Railway daily final report send failed for %s; retrying in 5 minutes.",day)
                await asyncio.sleep(300)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Daily final report worker error: %s",exc)
            await asyncio.sleep(300)

@asynccontextmanager
async def lifespan(app:FastAPI):
 logger.info("Pinterest Autonomous Agent v4.0.0 starting... quality_patch=%s",QUALITY_PATCH_VERSION);logger.info("Quota governor: %s",quota.snapshot());logger.info("Amazon layer source=composio amazon_api_credentials_present=%s mode=%s",amazon_credentials_present(),SCHEDULER_MODE)
 registration_task=None
 pin_a_worker=None
 daily_report_worker=None
 if MCP_PATH:registration_task=asyncio.create_task(register_custom_mcp_with_retry())
 startup_pin_count=int(os.getenv("PIN_COMMAND_ON_START","0") or "0")
 if startup_pin_count>0:
  async def _run_startup_pin_command():
   marker="/data/pin_command_"+str(startup_pin_count)+".done"
   try:
    if os.path.exists(marker):
     logger.info("Startup Pin command %s already consumed",startup_pin_count);return
    class _BG:
     def add_task(self,fn,*args):asyncio.create_task(fn(*args))
    result=await amazon_discover_submit(DiscoverSubmitRequest(count=startup_pin_count,exclude_asins=[]),_BG(),True)
    os.makedirs("/data",exist_ok=True)
    with open(marker,"w") as f:json.dump({"count":startup_pin_count,"result":result},f,default=str)
    logger.info("STARTUP PIN %s COMPLETED: %s",startup_pin_count,json.dumps(result,separators=(",",":"))[:5000])
   except Exception as exc:logger.exception("STARTUP PIN %s FAILED: %s",startup_pin_count,exc)
  asyncio.create_task(_run_startup_pin_command(),name=f"startup-pin-{startup_pin_count}")
 else:logger.warning("MCP bridge disabled: MCP_BRIDGE_TOKEN is not configured") if not MCP_PATH else logger.info("MCP bridge enabled at configured protected endpoint")
 async def _enqueue_for_amazon(url:str,target_board_id:str|None=None,target_board_name:str|None=None,force_new:bool=False):
  class _BG:
   def add_task(self,fn,*args):asyncio.create_task(fn(*args))
  r=await enqueue_job(url,_BG(),target_board_id=target_board_id,target_board_name=target_board_name,force_new=force_new);return {"job_id":r.job_id,"status":r.status,"message":r.message}
 async def _list_boards_for_amazon():
  try:
   data=await agent_module.run_composio_tool("PINTEREST_LIST_BOARDS",{});return data.get("items") or data.get("boards") or []
  except Exception as e:logger.warning("Amazon board listing failed: %s",e);return []
 async def _wait_job(job_id:str):
  for _ in range(180):
   await asyncio.sleep(10);job=job_store.get(job_id)
   if not job:return {"status":"missing"}
   if job.status.value in ("completed","completed_partial","failed"):return {"status":job.status.value,"error":job.error,"result":job.result}
  return {"status":"timeout"}
 app.state.amazon_enqueue=_enqueue_for_amazon;app.state.amazon_list_boards=_list_boards_for_amazon;app.state.amazon_wait_job=_wait_job
 await amazon_scheduler.start(enqueue=_enqueue_for_amazon,list_boards=_list_boards_for_amazon,wait_job=_wait_job)
 pin_a_worker=None
 if PIN_A_EXECUTOR=="worker":
  logger.info("Pin A execution delegated to dedicated Railway worker; web-local dispatcher disabled")
 else:
  pin_a_worker=asyncio.create_task(_pin_a_request_worker(),name="pin-a-durable-worker")
 daily_report_worker=asyncio.create_task(_daily_final_report_worker(),name="daily-final-report-worker")
 await _resume_pin_n_requests()
 yield
 if daily_report_worker:
  daily_report_worker.cancel()
  try: await daily_report_worker
  except asyncio.CancelledError: pass
 if pin_a_worker:
  pin_a_worker.cancel()
  try: await pin_a_worker
  except asyncio.CancelledError: pass
 await amazon_scheduler.stop_daily_session()
 await amazon_scheduler.stop()
 logger.info("Shutting down...")
app=FastAPI(title="Pinterest Autonomous Agent",description="Submit a product/affiliate URL. Agent researches, creates two exact-product Pins with Amazon gallery images, publishes and verifies.",version="4.4.0",lifespan=lifespan)
if MCP_PATH:app.include_router(mcp_router,prefix=MCP_PATH)
class SubmitRequest(BaseModel):url:str=Field(...,description="Product/affiliate URL. Exact URL preserved as destination for all pins.")
class SubmitResponse(BaseModel):job_id:str;status:str;message:str
class StatusResponse(BaseModel):job_id:str;status:str;progress:Optional[str]=None;result:Optional[Dict[str,Any]]=None;error:Optional[str]=None;created_at:str;updated_at:str
class BatchRequest(BaseModel):
 batch:int=Field(1,ge=1,le=10)
 scheduler_run_id:Optional[str]=None
 scheduled_local_time:Optional[str]=None
 github_delay_seconds:int=0
 github_queued_runs:int=0
 github_active_runs:int=0
 github_load_class:str="UNKNOWN"
 scheduler_run_id:Optional[str]=None
 scheduled_local_time:Optional[str]=None
 github_delay_seconds:int=0
 github_queued_runs:int=0
 github_active_runs:int=0
 github_load_class:str="UNKNOWN"
class PinALedgerRPCRequest(BaseModel):
 operation:str
 args:Dict[str,Any]=Field(default_factory=dict)
class BatchSubmitRequest(BaseModel):
 urls:List[str]=Field(...,min_length=1,max_length=50,description="List of already-resolved Amazon US product/affiliate URLs")
 wait:bool=Field(False,description="If true, wait briefly for job acceptance only; does not wait for full product Pin completion")
class DiscoverSubmitRequest(BaseModel):
 count:int=Field(...,ge=1,le=50,description="Number of distinct Amazon US products to discover and submit")
 exclude_asins:Optional[List[str]]=Field(default=None,description="Optional ASIN exclude list")
class RepairItem(BaseModel):
 url:str
 pin_ids:List[str]=Field(default_factory=list,max_length=4)
 retry_pin_indices:List[int]=Field(default_factory=list,max_length=4)
 target_board_id:Optional[str]=None
 target_board_name:Optional[str]=None
class RepairRequest(BaseModel):
 items:List[RepairItem]=Field(...,min_length=1,max_length=10)
async def enqueue_job(url_str:str,background_tasks:BackgroundTasks,target_board_id:Optional[str]=None,target_board_name:Optional[str]=None,force_new:bool=False)->SubmitResponse:
 async with _enqueue_lock:
  existing=job_store.find_by_url(url_str)
  if existing and not force_new:return SubmitResponse(job_id=existing.job_id,status=existing.status.value,message="Existing job reused; duplicate Pinterest workflow was not started.")
  if not quota.reserve_job():raise HTTPException(status_code=429,detail={"message":"Monthly safe Pinterest capacity reached; job not started.","quota":quota.snapshot()})
  job_id=str(uuid.uuid4());job=Job(job_id=job_id,url=url_str,status=JobStatus.QUEUED,progress=f"Job accepted — {PINS_PER_PRODUCT}-Pin workflow queued",target_board_id=target_board_id,target_board_name=target_board_name);job_store.save(job);background_tasks.add_task(run_job,job_id,url_str);return SubmitResponse(job_id=job_id,status=JobStatus.QUEUED.value,message=f"Job accepted. {PINS_PER_PRODUCT} Pins will be researched, imaged, published and verified. Poll /status/{{job_id}}")
@app.get("/health")
async def health():return {"status":"ok","service":"pinterest-autonomous-agent","version":"4.4.0","build_revision":BUILD_REVISION,"pins_per_product":PINS_PER_PRODUCT,"product_image_policy":IMAGE_POLICY_REVISION,"pin_a_executor":PIN_A_EXECUTOR,"pin_a_worker_rpc_configured":bool(PIN_A_WORKER_SECRET),"destination_policy":"canonical_amazon_us_asin_and_pinterest_readback_verified","quality_patch_version":QUALITY_PATCH_VERSION,"mcp_bridge":bool(MCP_PATH),"amazon":{"credentials_present":not amazon_discovery_dormant(),"source":"composio_amazon","amazon_api_credentials_present":amazon_credentials_present(),"scheduler":amazon_scheduler.status,"scheduler_mode":SCHEDULER_MODE,"required_primary_boards":REQUIRED_PRIMARY_SLOTS,"published_registry_count":registry.count_success()},"time":datetime.now(timezone.utc).isoformat()}
@app.get("/quota")
async def quota_status(_:bool=Depends(verify_secret)):return quota.snapshot()
@app.post("/submit",response_model=SubmitResponse)
async def submit(body:SubmitRequest,background_tasks:BackgroundTasks,_:bool=Depends(verify_secret)):
 try:url_str=extract_url(body.url)
 except ValueError as e:raise HTTPException(status_code=400,detail=str(e))
 return await enqueue_job(url_str,background_tasks)
@app.post("/repair-pins")
async def repair_pins(body:RepairRequest,background_tasks:BackgroundTasks,_:bool=Depends(verify_manual_oidc)):
    """Explicit repair-only route: delete specified bad Pins, release their logical claims, then rerun the unchanged product workflow."""
    results=[]
    for item in body.items:
        url=extract_url(item.url)
        deleted=[]
        try:
            if item.retry_pin_indices:
                if any(int(i)<1 or int(i)>PINS_PER_PRODUCT for i in item.retry_pin_indices):
                    raise HTTPException(status_code=400,detail=f"retry_pin_indices must be within 1..{PINS_PER_PRODUCT}")
                publication_guard.guard.release_for_repair(url,item.retry_pin_indices)
            for pin_id in item.pin_ids:
                pid=str(pin_id).strip()
                if not re.fullmatch(r"\d+",pid):
                    raise HTTPException(status_code=400,detail=f"Invalid Pinterest Pin ID: {pid}")
                try:
                    await agent_module.run_composio_tool("PINTEREST_DELETE_PIN",{"pin_id":pid},retries=1)
                except Exception as delete_error:
                    msg=str(delete_error).lower()
                    if "404" not in msg and "not found" not in msg:
                        raise
                try:
                    await agent_module.run_composio_tool("PINTEREST_GET_PIN",{"pin_id":pid},retries=0)
                    raise RuntimeError(f"Pin {pid} still exists after delete")
                except Exception as verify_error:
                    if "404" not in str(verify_error) and "not found" not in str(verify_error).lower():
                        raise
                deleted.append(pid)
            if not item.retry_pin_indices:
                publication_guard.guard.release_for_repair(url)
            resp=await enqueue_job(url,background_tasks,target_board_id=item.target_board_id,target_board_name=item.target_board_name,force_new=True)
            results.append({"url":url,"deleted_pin_ids":deleted,"job_id":resp.job_id,"status":resp.status,"message":resp.message,"target_board_id":item.target_board_id})
        except Exception as e:
            results.append({"url":url,"deleted_pin_ids":deleted,"status":"failed","error":str(e)[:1000]})
    return {"requested":len(body.items),"accepted":sum(1 for r in results if r.get("job_id")),"results":results,"workflow":"existing_shared_submit_pipeline","pins_per_product":PINS_PER_PRODUCT}

@app.get("/status/{job_id}",response_model=StatusResponse)
async def status(job_id:str,_:bool=Depends(verify_secret)):
 job=job_store.get(job_id)
 if not job:raise HTTPException(status_code=404,detail="Job not found")
 return StatusResponse(job_id=job.job_id,status=job.status.value,progress=job.progress,result=job.result,error=job.error,created_at=job.created_at,updated_at=job.updated_at)

class VideoBatchRequest(BaseModel):
 batch:int=Field(1,ge=1,le=10)
 fallback:bool=False

class KaggleVideoCheckpointRequest(BaseModel):
 pair_start:int=Field(...,description="One of 1,3,5,7,9")
 run_id:str=Field(...,min_length=8,max_length=200)
 status:str=Field(...,min_length=2,max_length=32)
 error:Optional[str]=None

class VideoPairRecoveryRequest(BaseModel):
 pair_start:int=Field(...,description="One of 1,3,5,7,9")

def _video_auth(secret):
 if VIDEO_BRIDGE_SECRET and secret and hmac.compare_digest(secret,VIDEO_BRIDGE_SECRET): return True
 raise HTTPException(status_code=401,detail="Invalid or missing video bridge authentication")

@app.post("/video/batch")
async def video_batch(body:VideoBatchRequest,x_video_secret:Optional[str]=Header(None,alias="X-Video-Secret")):
 _video_auth(x_video_secret); day=daily_ledger.today_str(); batch=int(body.batch); jobs=daily_ledger.video_batch(day,batch)
 try:
  selected=daily_ledger.selected_video_source_batch(day,batch); existing_slots={int(j.get("slot") or 0) for j in jobs}
  for item in selected:
   if item["slot"] not in existing_slots:
    daily_ledger.enqueue_video_job(day,batch,item["slot"],item["asin"],item["product_url"],affiliate_url=item.get("affiliate_url"),source="pinterest",title=None)
  jobs=daily_ledger.video_batch(day,batch)
 except Exception as exc:
  logger.exception("Video follower could not reconstruct Pinterest-selected slots: %s",exc)
 if len(jobs)>=BATCH_SIZE:
  return {"status":"ready","day":day,"batch":batch,"source":"pinterest","jobs":jobs[:BATCH_SIZE]}
 return {"status":"waiting","day":day,"batch":batch,"jobs":jobs[:BATCH_SIZE],"fallback_discovery_disabled":True}

@app.get("/video/fallback/status")
async def video_fallback_status():
 return pair_status()

@app.post("/video/pair-recovery")
async def video_pair_recovery(body:VideoPairRecoveryRequest,_:bool=Depends(verify_manual_oidc)):
 if int(body.pair_start) not in (1,3,5,7,9):
  raise HTTPException(status_code=400,detail="pair_start must be 1,3,5,7,9")
 result=daily_ledger.reset_video_pair_for_recovery(daily_ledger.today_str(),int(body.pair_start))
 # Explicit recovery must take ownership immediately; do not wait on a stale
 # Kaggle RUNNING/UNKNOWN state after the operator requested a clean Video A run.
 from video_fallback import _run_pair, ACTIVE
 day=daily_ledger.today_str(); start=int(body.pair_start); key=f"{day}:{start}"
 if not ACTIVE.get(key):
  task=asyncio.create_task(_run_pair(day,start,None)); ACTIVE[key]=task
 return {"status":"video_pair_recovery_started","recovery":result,"pair_status":pair_status()}

@app.post("/video/github-checkpoint")
async def video_github_checkpoint(body:KaggleVideoCheckpointRequest,_:bool=Depends(verify_manual_oidc)):
 if int(body.pair_start) not in (1,3,5,7,9):
  raise HTTPException(status_code=400,detail="pair_start must be 1,3,5,7,9")
 status=str(body.status).upper()
 day=daily_ledger.today_str()
 from kaggle_video_handshake import upsert_run,complete_run,get_run
 if status=="RUNNING":
  row=upsert_run(body.run_id,day,int(body.pair_start),status="RUNNING",metadata={"source":"github-actions","run_id":body.run_id})
  return {"status":"recorded","kaggle":row,"pair_status":pair_status(day)}
 if status in ("FAILED","INCOMPLETE"):
  row=complete_run(body.run_id,status,status if body.error else None)
  result=await on_pinterest_batch_start(day,int(body.pair_start)+1)
  return {"status":"fallback_requested","kaggle":row,"fallback":result,"pair_status":pair_status(day)}
 if status=="COMPLETED":
  upsert_run(body.run_id,day,int(body.pair_start),status="RUNNING",metadata={"source":"github-actions","run_id":body.run_id})
  row=complete_run(body.run_id,"COMPLETED",None)
  from composio_video_verify import verify_run
  external=verify_run(body.run_id)
  if external.get("available") and external.get("complete"):
   state=daily_ledger.get_video_pair_state(); next_start=int(state.get("next_pair_start") or 1)
   if next_start!=int(body.pair_start):
    return {"status":"kaggle_completed_already_advanced","kaggle":row,"composio":external,"advanced":False,"pair_status":pair_status(day)}
   advanced=daily_ledger.advance_video_pair(int(body.pair_start),day,reason="github_kaggle_completed_composio_verified")
   return {"status":"kaggle_completed_verified","kaggle":row,"composio":external,"advanced":advanced,"pair_status":pair_status(day)}
  fallback=await on_pinterest_batch_start(day,int(body.pair_start)+1)
  return {"status":"kaggle_completed_unverified","kaggle":row,"composio":external,"fallback":fallback,"pair_status":pair_status(day)}
 raise HTTPException(status_code=400,detail="status must be RUNNING, COMPLETED, FAILED, or INCOMPLETE")

@app.post("/video/job/{batch}/{slot}/claim")
async def video_job_claim(batch:int,slot:int,x_video_secret:Optional[str]=Header(None,alias="X-Video-Secret")):
 _video_auth(x_video_secret); day=daily_ledger.today_str(); owner=f"kaggle-{uuid.uuid4().hex}"; return {"day":day,"batch":batch,"slot":slot,"owner":owner,"claim":daily_ledger.claim_video_job(day,batch,slot,owner)}

@app.post("/video/job/{batch}/{slot}/status")
async def video_job_status(batch:int,slot:int,status:str,owner:Optional[str]=None,error:Optional[str]=None,publication_json:Optional[str]=None,x_video_secret:Optional[str]=Header(None,alias="X-Video-Secret")):
 _video_auth(x_video_secret)
 day=daily_ledger.today_str()
 daily_ledger.mark_video_job(day,batch,slot,status,owner,error,publication_json)
 fallback=None
 if str(status).lower()=="failed" and owner and str(owner).startswith("kaggle-"):
  try:
   from video_fallback import on_kaggle_job_failure
   fallback=await on_kaggle_job_failure(day,int(batch),int(slot),error)
  except Exception as exc:
   logger.exception("Kaggle job fallback dispatch failed batch=%s slot=%s: %s",batch,slot,exc)
   fallback={"status":"railway_fallback_dispatch_failed","error":str(exc)[:1000]}
 return {"status":"recorded","day":day,"batch":batch,"slot":slot,"fallback":fallback}

@app.post("/video/publish")
async def video_publish(request:Request,x_video_secret:Optional[str]=Header(None,alias="X-Video-Secret")):
 _video_auth(x_video_secret); form=await request.form(); upload=form.get("file")
 if upload is None or not hasattr(upload,"read"): raise HTTPException(status_code=400,detail="multipart file is required")
 title=str(form.get("title") or "Amazon Product Find")[:180]; text=str(form.get("text") or "Shop now — link in post.")[:4000]; filename=str(getattr(upload,"filename","video.mp4") or "video.mp4"); data=await upload.read()
 if len(data)>100*1024*1024: raise HTTPException(status_code=413,detail="video exceeds 100 MB")
 bridge_dir=os.path.join(os.getenv("DATA_DIR","/data"),"video_bridge"); os.makedirs(bridge_dir,exist_ok=True); path=os.path.join(bridge_dir,f"{uuid.uuid4().hex}_{re.sub(r'[^A-Za-z0-9_.-]','_',filename)}")
 with open(path,"wb") as f:f.write(data)
 try:
  from video_publisher import publish_video
  return await asyncio.to_thread(publish_video,path,title,text,pending_platforms)
 finally:
  try: os.remove(path)
  except Exception: pass


@app.post("/video/music/next")
async def video_music_next(x_video_secret:Optional[str]=Header(None,alias="X-Video-Secret")):
 _video_auth(x_video_secret); return daily_ledger.next_video_music([f"track{i:02d}" for i in range(1,17)])
@app.get("/amazon/status")
async def amazon_status(_:bool=Depends(verify_secret)):
 return {"credentials_present":not amazon_discovery_dormant(),"source":"composio_amazon","amazon_api_credentials_present":amazon_credentials_present(),"scheduler":amazon_scheduler.status,"scheduler_mode":SCHEDULER_MODE,"daily":daily_ledger.get_day_status(),"scheduler_events":daily_ledger.latest_scheduler_events(),"published_count":registry.count_success(),"required_primary_boards":REQUIRED_PRIMARY_SLOTS}
@app.post("/amazon/manual-submit")
async def amazon_manual_submit(body:BatchSubmitRequest,background_tasks:BackgroundTasks,_:bool=Depends(verify_manual_oidc)):
 """Authenticated GitHub-OIDC bridge for explicit Amazon US affiliate URLs; feeds the unchanged /submit pipeline."""
 if not body.urls:raise HTTPException(status_code=400,detail="urls must be a non-empty list")
 if len(body.urls)>MAX_BATCH:raise HTTPException(status_code=400,detail=f"max {MAX_BATCH} urls per batch")
 prepared=await prepare_batch_items(body.urls)
 results=[]
 for item in prepared:
  entry={"input_url":item.get("input_url"),"asin":item.get("asin"),"affiliate_url":item.get("affiliate_url"),"product_url":item.get("product_url"),"status":item.get("status"),"job_id":None,"message":item.get("message"),"error":item.get("error")}
  if item.get("status")!="accepted" or not item.get("affiliate_url"):
   results.append(entry);continue
  try:
   resp=await enqueue_job(item["affiliate_url"],background_tasks)
   entry["job_id"]=resp.job_id;entry["status"]=resp.status;entry["message"]=resp.message
  except HTTPException as he:
   entry["status"]="failed";entry["error"]=str(he.detail);entry["message"]=str(he.detail)
  except Exception as e:
   entry["status"]="failed";entry["error"]=str(e)[:500];entry["message"]=entry["error"]
  results.append(entry)
 return {"requested":len(body.urls),"accepted":sum(1 for r in results if r.get("job_id")),"skipped":sum(1 for r in results if r.get("status")=="skipped"),"rejected":sum(1 for r in results if r.get("status") in ("rejected","failed") and not r.get("job_id")),"results":results,"pipeline":"existing_/submit_job_pipeline","affiliate_tag":"desiredplus-20"}

PIN_A_LEDGER_RPC_OPERATIONS=frozenset({
 "today_str","get_day_status","next_unfinished_batch","is_day_complete",
 "reclaim_orphaned_batches","reclaim_stale_processing","ensure_day",
 "next_recovery_slot","claim_recovery_slot","mark_slot","next_pending_slot",
 "claim_slot","try_begin_batch","complete_batch","historical_selected_asins",
 "enqueue_video_job","close_day","record_scheduler_event","enqueue_pin_a_request",
 "recover_pin_a_requests","claim_next_pin_a_request","finish_pin_a_request","job_id_used","reconcile_duplicate_successes"
})

@app.post("/internal/pin-a/ledger",include_in_schema=False)
async def internal_pin_a_ledger(body:PinALedgerRPCRequest,x_pin_a_worker_secret:Optional[str]=Header(None,alias="X-Pin-A-Worker-Secret")):
 if not PIN_A_WORKER_SECRET:raise HTTPException(status_code=503,detail="Pin A worker RPC secret is not configured")
 if not x_pin_a_worker_secret or not hmac.compare_digest(x_pin_a_worker_secret,PIN_A_WORKER_SECRET):raise HTTPException(status_code=401,detail="Invalid Pin A worker secret")
 operation=str(body.operation or "").strip();args=body.args or {}
 try:
  if operation=="quota_reserve_job":result=await asyncio.to_thread(quota.reserve_job)
  elif operation=="quota_record_job":result=await asyncio.to_thread(quota.record_job,bool(args.get("success")))
  elif operation=="quota_snapshot":result=await asyncio.to_thread(quota.snapshot)
  elif operation in PIN_A_LEDGER_RPC_OPERATIONS:
   method=getattr(daily_ledger,operation)
   result=await asyncio.to_thread(method,**args)
  else:raise HTTPException(status_code=400,detail="Unsupported Pin A ledger operation")
  return {"ok":True,"result":jsonable_encoder(result)}
 except HTTPException:raise
 except TypeError as exc:
  logger.warning("Pin A ledger RPC argument error operation=%s",operation)
  raise HTTPException(status_code=400,detail="Invalid arguments for Pin A ledger operation") from exc
 except Exception as exc:
  logger.exception("Pin A ledger RPC failed operation=%s",operation)
  raise HTTPException(status_code=500,detail="Pin A ledger operation failed") from exc

@app.post("/pin-a")
async def pin_a_trigger(
    authorization: Optional[str]=Header(None),
    x_pin_a_secret: Optional[str]=Header(None,alias="X-Pin-A-Secret"),
    x_scheduler_secret: Optional[str]=Header(None,alias="X-Scheduler-Secret"),
    x_pin_a_source: Optional[str]=Header(None,alias="X-Pin-A-Source"),
    x_pin_a_request_id: Optional[str]=Header(None,alias="X-Pin-A-Request-ID"),
):
    """Durable Pin A wake endpoint. It persists the request; Railway owns execution and recovery."""
    authorized=False; cloudflare_authenticated=False
    for candidate, expected in (
        (x_pin_a_secret,API_SECRET),(x_pin_a_secret,CLOUDFLARE_WAKE_SECRET),(x_pin_a_secret,AMAZON_BATCH_SECRET),
        (x_scheduler_secret,API_SECRET),(x_scheduler_secret,CLOUDFLARE_WAKE_SECRET),(x_scheduler_secret,AMAZON_BATCH_SECRET)):
        if candidate and CLOUDFLARE_WAKE_SECRET and hmac.compare_digest(candidate,CLOUDFLARE_WAKE_SECRET): cloudflare_authenticated=True
        if candidate and expected and hmac.compare_digest(candidate,expected): authorized=True; break
    if not authorized and authorization and authorization.startswith("Bearer "):
        token=authorization.split(" ",1)[1].strip()
        try:
            key=_jwks.get_signing_key_from_jwt(token).key
            claims=jwt.decode(token,key,algorithms=["RS256"],issuer=GITHUB_ISSUER,audience=GITHUB_AUDIENCE,options={"require":["iss","sub","aud","exp","repository"]})
            if claims.get("repository")==GITHUB_REPO and claims.get("ref")=="refs/heads/main" and claims.get("event_name") in ("schedule","workflow_dispatch","repository_dispatch"): authorized=True
        except Exception as exc: logger.warning("Pin A GitHub OIDC authentication failed: %s",type(exc).__name__)
    if not authorized: raise HTTPException(status_code=401,detail="Invalid or missing Pin A authentication")
    source=(x_pin_a_source or "unknown").strip()[:200]
    request_id=(x_pin_a_request_id or str(uuid.uuid4())).strip()[:200]
    day=daily_ledger.today_str()
    if cloudflare_authenticated:
        allowed,local_now=cloudflare_wake_allowed()
        if not allowed:
            return {"status":"ignored","source":source,"request_id":request_id,"reason":"outside_cloudflare_watchdog_window","local_time":local_now.isoformat(),"window":"06:00-14:00 Asia/Kathmandu"}
    daily_ledger.record_scheduler_event(day=day,batch_requested=1,scheduler_run_id=f"pin-a:{request_id}",scheduled_local_time="pin-a",github_delay_seconds=0,github_queued_runs=0,github_active_runs=0,github_load_class="PIN_A")
    req=daily_ledger.enqueue_pin_a_request(request_id,source,day)
    logger.info("Pin A durable request accepted request_id=%s source=%s status=%s",request_id,source,req["status"])
    return {"status":"accepted","pin_a":True,"source":source,"request_id":request_id,"day":day,"request_status":req["status"],"scheduler":"railway_durable_pin_a_worker","message":"Pin A request persisted; Railway worker owns execution and recovery."}

@app.post("/amazon/run-batch")
async def amazon_run_batch(body:BatchRequest,x_scheduler_secret:Optional[str]=Header(None,alias="X-Scheduler-Secret"),x_pin_a_source:Optional[str]=Header(None,alias="X-Pin-A-Source"),x_pin_a_request_id:Optional[str]=Header(None,alias="X-Pin-A-Request-ID"),_:bool=Depends(verify_batch_secret)):
 if SCHEDULER_MODE!="external":raise HTTPException(status_code=409,detail="Amazon scheduler is not in external mode")
 day=daily_ledger.today_str()
 cloudflare_authenticated=bool(x_scheduler_secret and CLOUDFLARE_WAKE_SECRET and hmac.compare_digest(x_scheduler_secret,CLOUDFLARE_WAKE_SECRET))
 pin_a_source=(x_pin_a_source or ("cloudflare-compat" if cloudflare_authenticated else "legacy-scheduler")).strip()[:200]
 if cloudflare_authenticated:
  allowed,local_now=cloudflare_wake_allowed()
  if not allowed:
   logger.info("Cloudflare compatibility wake ignored outside scheduled window: local_time=%s window=06:00-14:00",local_now.isoformat())
   return {"status":"ignored","source":pin_a_source,"reason":"outside_cloudflare_watchdog_window","local_time":local_now.isoformat(),"window":"06:00-14:00 Asia/Kathmandu","day":day}
 daily_ledger.record_scheduler_event(day=day,batch_requested=body.batch,scheduler_run_id=body.scheduler_run_id,scheduled_local_time=body.scheduled_local_time,github_delay_seconds=body.github_delay_seconds,github_queued_runs=body.github_queued_runs,github_active_runs=body.github_active_runs,github_load_class=body.github_load_class)
 logger.info("Pin A compatibility activation via existing /amazon/run-batch source=%s requested_batch=%s github_run=%s",pin_a_source,body.batch,body.scheduler_run_id)
 logger.info("Amazon wake trigger requested_batch=%s github_run=%s delay=%ss queued=%s active=%s load=%s",body.batch,body.scheduler_run_id,body.github_delay_seconds,body.github_queued_runs,body.github_active_runs,body.github_load_class)
 if PIN_A_EXECUTOR=="worker":
  request_id=(x_pin_a_request_id or body.scheduler_run_id or f"run-batch:{uuid.uuid4()}").strip()[:200]
  req=await asyncio.to_thread(daily_ledger.enqueue_pin_a_request,request_id,pin_a_source,day)
  request_status=str(req.get("status") or "pending")
  status="already_completed" if request_status=="completed" else "already_running" if request_status=="running" else "accepted"
  next_batch=await asyncio.to_thread(daily_ledger.next_unfinished_batch,day=day)
  return {"status":status,"pin_a":True,"pin_a_source":pin_a_source,"request_id":request_id,"request_status":request_status,"scheduler":"dedicated_railway_pin_a_worker","github_trigger_batch":body.batch,"next_batch":next_batch,"day":day,"message":"Pin A request persisted; the dedicated Railway worker owns execution."}
 result=await amazon_scheduler.start_daily_session(app.state.amazon_enqueue,app.state.amazon_list_boards,app.state.amazon_wait_job,trigger_batch=body.batch)
 return {**result,"pin_a":True,"pin_a_source":pin_a_source,"scheduler":"railway_owned_daily_session","github_trigger_batch":body.batch,"day":day,"message":"Existing scheduler trigger also activates the Pin A layer; Railway owns the remaining daily batches and duplicate prevention."}
@app.post("/amazon/notification-check")
async def amazon_notification_check(_:bool=Depends(verify_batch_secret)):
    """Send the single consolidated final report for the current Nepal day."""
    day=daily_ledger.today_str()
    from amazon_alerts import notify_daily_final_status
    ok=await notify_daily_final_status(day)
    return {"status":"final_status" if ok else "final_status_send_failed","day":day,"notification":"single_daily_report"}

@app.post("/batch-submit")
async def batch_submit(body:BatchSubmitRequest,background_tasks:BackgroundTasks,_:bool=Depends(verify_secret)):
 """Accept a list of already-resolved Amazon US product URLs. Each accepted URL is fed into the existing single-product two-Pin job pipeline unchanged in routing."""
 if not body.urls:raise HTTPException(status_code=400,detail="urls must be a non-empty list")
 if len(body.urls)>MAX_BATCH:raise HTTPException(status_code=400,detail=f"max {MAX_BATCH} urls per batch")
 prepared=await prepare_batch_items(body.urls)
 results=[]
 for item in prepared:
  entry={"input_url":item.get("input_url"),"asin":item.get("asin"),"affiliate_url":item.get("affiliate_url"),"product_url":item.get("product_url"),"status":item.get("status"),"job_id":None,"message":item.get("message"),"error":item.get("error")}
  if item.get("status")!="accepted" or not item.get("affiliate_url"):
   results.append(entry);continue
  try:
   resp=await enqueue_job(item["affiliate_url"],background_tasks)
   entry["job_id"]=resp.job_id;entry["status"]=resp.status;entry["message"]=resp.message
  except HTTPException as he:
   entry["status"]="failed";entry["error"]=str(he.detail);entry["message"]=str(he.detail)
  except Exception as e:
   entry["status"]="failed";entry["error"]=str(e)[:500];entry["message"]=entry["error"]
  results.append(entry)
 accepted=sum(1 for r in results if r.get("job_id"))
 skipped=sum(1 for r in results if r.get("status")=="skipped")
 rejected=sum(1 for r in results if r.get("status") in ("rejected","failed") and not r.get("job_id"))
 return {"batch_size":len(body.urls),"accepted":accepted,"skipped":skipped,"rejected":rejected,"results":results,"pipeline":"existing_/submit_job_pipeline","note":"Each accepted URL enters the existing two-Pin research/publish/verify workflow. Poll /status/{job_id} for completion."}

@app.post("/amazon/discover-submit")
async def amazon_discover_submit(body:DiscoverSubmitRequest,background_tasks:BackgroundTasks,_:bool=Depends(verify_secret)):
 """Discover N distinct fresh Amazon US products using Pin-N-specific broad discovery, then submit each to the existing job pipeline. Pin N does not depend on Pin A board balancing."""
 n=int(body.count)
 if n<1 or n>MAX_BATCH:raise HTTPException(status_code=400,detail=f"count must be 1..{MAX_BATCH}")
 exclude=set(a.upper() for a in (body.exclude_asins or []) if a)
 live_boards=[]
 balance_meta={"available":False,"message":"Board balancing could not be verified because current Pinterest counts were unavailable."}
 try:
  from board_balance import extract_board_rows,balance_state,discovery_board_order
  data=await agent_module.run_composio_tool("PINTEREST_LIST_BOARDS",{})
  live_boards=data.get("items") or data.get("boards") or []
  balance_meta=balance_state(extract_board_rows(live_boards))
 except Exception as e:
  logger.warning("Live board fetch for balance failed: %s",e)
 try:
  discovered=await discover_pin_n_products(n,exclude_asins=exclude)
 except Exception as e:
  raise HTTPException(status_code=502,detail=f"discovery_failed:{type(e).__name__}:{e}")
 if not discovered:
  return {"requested":n,"discovered":0,"accepted":0,"skipped":0,"rejected":0,"results":[],"board_balance":balance_meta,"message":"No distinct unpublished Amazon US products found"}
 urls=[d["affiliate_url"] for d in discovered if d.get("affiliate_url")]
 prepared=await prepare_batch_items(urls,exclude_asins=exclude)
 title_by_asin={ (d.get("asin") or "").upper():d.get("title") for d in discovered }
 _store_pin_n_title_evidence(title_by_asin)
 target_by_asin={ (d.get("asin") or "").upper():{"board":d.get("target_board_name"),"mode":d.get("balance_mode")} for d in discovered }
 results=[]
 for item in prepared:
  entry={"input_url":item.get("input_url"),"asin":item.get("asin"),"title":title_by_asin.get((item.get("asin") or "").upper()),"affiliate_url":item.get("affiliate_url"),"product_url":item.get("product_url"),"status":item.get("status"),"job_id":None,"message":item.get("message"),"error":item.get("error"),"target_board":(target_by_asin.get((item.get("asin") or "").upper()) or {}).get("board"),"balance_mode":(target_by_asin.get((item.get("asin") or "").upper()) or {}).get("mode")}
  if item.get("status")!="accepted" or not item.get("affiliate_url"):
   results.append(entry);continue
  try:
   resp=await enqueue_job(item["affiliate_url"],background_tasks)
   entry["job_id"]=resp.job_id;entry["status"]=resp.status;entry["message"]=resp.message
  except HTTPException as he:
   entry["status"]="failed";entry["error"]=str(he.detail);entry["message"]=str(he.detail)
  except Exception as e:
   entry["status"]="failed";entry["error"]=str(e)[:500];entry["message"]=entry["error"]
  results.append(entry)
 accepted=sum(1 for r in results if r.get("job_id"))
 skipped=sum(1 for r in results if r.get("status")=="skipped")
 rejected=sum(1 for r in results if r.get("status") in ("rejected","failed") and not r.get("job_id"))
 return {"requested":n,"discovered":len(discovered),"accepted":accepted,"skipped":skipped,"rejected":rejected,"results":results,"board_balance":{"available":balance_meta.get("available"),"state":balance_meta.get("state"),"spread":balance_meta.get("spread"),"message":balance_meta.get("message"),"snapshot":balance_meta.get("snapshot")},"pipeline":"existing_/submit_job_pipeline","tag":"desiredplus-20","note":"Discovery used live board pin counts + COMPOSIO_SEARCH_AMAZON + tag injection. Each accepted product uses the existing two-Pin pipeline."}

async def _pin_n_write(request_id:str,data:Dict[str,Any]):
 os.makedirs(PIN_N_REQUEST_DIR,exist_ok=True)
 tmp=os.path.join(PIN_N_REQUEST_DIR,request_id+".json.tmp");path=os.path.join(PIN_N_REQUEST_DIR,request_id+".json")
 with open(tmp,"w",encoding="utf-8") as f:json.dump(data,f,default=str,separators=(",",":"))
 os.replace(tmp,path)

async def _pin_n_read(request_id:str)->Optional[Dict[str,Any]]:
 path=os.path.join(PIN_N_REQUEST_DIR,request_id+".json")
 try:
  with open(path,encoding="utf-8") as f:return json.load(f)
 except FileNotFoundError:return None
 except Exception:return None

async def _run_pin_n_request(request_id:str,count:int,exclude_asins:List[str]):
 await _pin_n_write(request_id,{"request_id":request_id,"requested":count,"status":"running","discovered":0,"accepted":0,"started_at":datetime.now(timezone.utc).isoformat()})
 class _BG:
  def add_task(self,fn,*args):asyncio.create_task(fn(*args))
 try:
  result=await amazon_discover_submit(DiscoverSubmitRequest(count=count,exclude_asins=exclude_asins),_BG(),True)
  result={"request_id":request_id,**result,"status":"accepted" if int(result.get("accepted",0))==count else "partial"}
  await _pin_n_write(request_id,result)
 except Exception as exc:
  result={"request_id":request_id,"requested":count,"discovered":0,"accepted":0,"status":"failed","error":f"{type(exc).__name__}:{exc}"}
  await _pin_n_write(request_id,result)
 finally:
  _pin_n_tasks.pop(request_id,None)

async def _resume_pin_n_requests():
 os.makedirs(PIN_N_REQUEST_DIR,exist_ok=True)
 try:names=os.listdir(PIN_N_REQUEST_DIR)
 except Exception:return
 for name in names:
  if not name.endswith(".json"):continue
  request_id=name[:-5]
  state=await _pin_n_read(request_id)
  if not state or state.get("status") not in ("queued","running"):continue
  count=int(state.get("requested") or 0)
  if 1<=count<=MAX_BATCH and request_id not in _pin_n_tasks:
   task=asyncio.create_task(_run_pin_n_request(request_id,count,list(state.get("exclude_asins") or [])),name=f"pin-n-{request_id}")
   _pin_n_tasks[request_id]=task

@app.get("/amazon/pin-count")
async def amazon_pin_count_get(count:int=1,request_id:Optional[str]=None,authorization:Optional[str]=Header(None),_:bool=Depends(verify_manual_oidc)):
 """Authenticated GitHub-OIDC Pin N trigger. Returns immediately; discovery/publishing runs durably in the background."""
 if count<1 or count>MAX_BATCH:raise HTTPException(status_code=400,detail=f"count must be 1..{MAX_BATCH}")
 rid=(request_id or str(uuid.uuid4())).strip()[:120]
 if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}",rid):raise HTTPException(status_code=400,detail="invalid request_id")
 existing=await _pin_n_read(rid)
 if existing and existing.get("status") in ("queued","running","accepted","partial"):return {"request_id":rid,**existing}
 state={"request_id":rid,"requested":count,"status":"queued","discovered":0,"accepted":0,"exclude_asins":[],"queued_at":datetime.now(timezone.utc).isoformat()}
 await _pin_n_write(rid,state)
 task=asyncio.create_task(_run_pin_n_request(rid,count,[]),name=f"pin-n-{rid}");_pin_n_tasks[rid]=task
 return {"request_id":rid,"requested":count,"status":"queued","message":"Pin N accepted for background processing; poll /amazon/pin-count/status"}
 
@app.get("/amazon/pin-count/status")
async def amazon_pin_count_status(request_id:str,authorization:Optional[str]=Header(None),_:bool=Depends(verify_manual_oidc)):
 state=await _pin_n_read(request_id.strip())
 if not state:raise HTTPException(status_code=404,detail="Pin N request not found")
 return state

@app.get("/")
async def root():return {"service":"Pinterest Autonomous Agent","version":"4.2.0","endpoints":{"health":"GET /health","submit":"POST /submit body: {\"url\": \"<product_url>\"}","status":"GET /status/{job_id}","quota":"GET /quota","amazon_status":"GET /amazon/status","amazon_batch":"POST /amazon/run-batch body: {\"batch\":1|2|3}","batch_submit":"POST /batch-submit body: {\"urls\":[\"<amazon_us_url\",...]}","amazon_discover_submit":"POST /amazon/discover-submit body: {\"count\":N}"},"usage":"Send one product/affiliate URL. System creates 2 verified Pins per product automatically."}
async def run_job(job_id:str,url:str):
 try:
  job_store.update(job_id,status=JobStatus.RUNNING,progress=f"Starting {PINS_PER_PRODUCT}-pin workflow")
  result=await process_pinterest_job(job_id,url,job_store)
  try:
   image_items=[]
   for pin in result.get("pins") or []:
    if isinstance(pin,dict) and pin.get("image_url"):
     image_items.append({"url":pin.get("image_url"),"provider":pin.get("image_provider"),"id":pin.get("image_id"),"score":pin.get("image_score"),"license":pin.get("license"),"pin_number":pin.get("pin_number"),"strategy":pin.get("strategy")})
   asin=extract_asin(url) or extract_asin(str(result.get("source_url") or ""))
   if asin and image_items:
    attached=daily_ledger.attach_video_images(daily_ledger.today_str(),asin,image_items)
    logger.info("Video image handoff asin=%s images=%s rows=%s",asin,len(image_items),attached)
  except Exception as image_handoff_error:
   logger.warning("Video image handoff skipped for job %s: %s",job_id,image_handoff_error)
  quota.record_job(bool(result.get("pins_published")))
  result["quota"]=quota.snapshot()
  supervisor_status=str(result.get("pin_supervisor_status") or "")
  published_count=int(result.get("pins_published") or 0)
  verified_count=int(result.get("verified_pins") or sum(1 for p in (result.get("pins") or []) if isinstance(p,dict) and p.get("verified")))
  if supervisor_status=="completed" or verified_count>=PINS_PER_PRODUCT:
   final_status=JobStatus.COMPLETED
  elif supervisor_status=="completed_partial" or verified_count>0 or published_count>0:
   final_status=JobStatus.COMPLETED_PARTIAL
  else:
   final_status=JobStatus.FAILED
  job_store.update(job_id,status=final_status,progress="Finished",result=result)
  try:
   pins=result.get("pins") or [];pin_ids=[str(p.get("pin_id")) for p in pins if p.get("pin_id")];verified=bool(pins) and len(pins)==PINS_PER_PRODUCT and all(bool(p.get("verified")) for p in pins);dest=next((p.get("destination_url") for p in pins if p.get("destination_url")),None) or url;registry.record_success(affiliate_url=dest,product_url=url,source="manual",job_id=job_id,board_id=str(result.get("board_id") or "") or None,asin=extract_asin(dest) or extract_asin(url),pinterest_verified=verified,pin_ids=pin_ids)
  except Exception as e:logger.warning("Published registry update skipped: %s",e)
  logger.info("Job %s completed with status=%s: %s",job_id,final_status.value,result.get("summary"))
 except Exception as e:quota.record_job(False);logger.exception("Job %s failed",job_id);job_store.update(job_id,status=JobStatus.FAILED,progress="Failed",error=str(e))
