"""External-wake Amazon scheduler feeding the existing Pinterest pipeline."""
from __future__ import annotations
import asyncio,logging,os,uuid,json
from datetime import datetime,timezone
from typing import Any,Awaitable,Callable,Dict,List
from amazon_client import amazon_credentials_present
from amazon_boards import build_slot_specs,REQUIRED_PRIMARY_SLOTS,classify_live_boards,BOARD_SCOPES
from amazon_discovery import MAX_REPLACEMENTS_PER_SLOT,discover_for_board,discover_global,is_dormant
from amazon_composio_discovery import discover_category
from daily_ledger import ledger, SLOT_COUNT, BATCH_SIZE
from video_fallback import on_pinterest_batch_start
from published_registry import registry
from amazon_alerts import send_failure_alert
from pin_config import PINS_PER_PRODUCT
logger=logging.getLogger("pinterest-agent.amazon_scheduler")
_discovery_lock=asyncio.Lock()
SLOT_INTERVAL_SEC=int(os.getenv("AMAZON_SLOT_INTERVAL_SEC",str(48*60)));PIN_BLOCK_COOLDOWN_MIN=int(os.getenv("PINTEREST_BLOCK_COOLDOWN_MIN","30") or "30");PIN_BLOCK_MAX_COOLDOWN_MIN=int(os.getenv("PINTEREST_BLOCK_MAX_COOLDOWN_MIN","360") or "360");SCHEDULER_ENABLED=os.getenv("AMAZON_SCHEDULER_ENABLED","true").lower() in ("1","true","yes");SCHEDULER_MODE=os.getenv("AMAZON_SCHEDULER_MODE","external").strip().lower()
EnqueueFn=Callable[[str],Awaitable[Dict[str,Any]]];ListBoardsFn=Callable[[],Awaitable[List[Dict[str,Any]]]];WaitJobFn=Callable[[str],Awaitable[Dict[str,Any]]]
def pinterest_any_verified(result:Dict[str,Any])->bool:
 pins=result.get("pins") if isinstance(result,dict) else None
 return isinstance(pins,list) and any(isinstance(p,dict) and bool(p.get("verified")) and bool(p.get("pin_id")) and bool(p.get("destination_url")) for p in pins)
def pinterest_target_verified(result:Dict[str,Any])->bool:
 pins=result.get("pins") if isinstance(result,dict) else None
 return isinstance(pins,list) and len(pins)==PINS_PER_PRODUCT and all(isinstance(p,dict) and bool(p.get("verified")) for p in pins)
class AmazonScheduler:
 def __init__(self):
  self._task=None;self._stop=asyncio.Event();self._daily_task=None;self._daily_stop=asyncio.Event();self._daily_day=None
  self.status={"running":False,"dormant_reason":None,"last_tick":None,"mode":SCHEDULER_MODE,"current_batch":None,"source":"composio","pinterest_circuit_breaker":{"active":False,"until":None,"cooldown_minutes":0},"daily_session":{"running":False,"day":None,"started_at":None,"completed_at":None,"next_batch":None}}
 async def start_daily_session(self,enqueue,list_boards,wait_job=None,trigger_batch=None):
  if SCHEDULER_MODE!="external": return {"status":"ignored","reason":"not_external_mode"}
  day=ledger.today_str()
  try:
   reconciled=ledger.reconcile_duplicate_successes(day)
   if reconciled.get("count"):logger.warning("Reclassified duplicate successful Pin A slots day=%s slots=%s",day,reconciled.get("corrected_slots"))
  except Exception as reconcile_error:logger.warning("Duplicate-slot reconciliation unavailable day=%s: %s",day,reconcile_error)
  try:
   ds=ledger.get_day_status(day); logger.info("Pin A ledger diagnostic day=%s status=%s success_count=%s unfinished=%s",day,ds.get("status"),ds.get("success_count"),ledger.next_unfinished_batch(day))
  except Exception as e: logger.warning("Pin A ledger diagnostic unavailable: %s",e)
  if self._daily_task and not self._daily_task.done():
   if self._daily_day==day:
    return {"status":"already_running","day":day,"next_batch":ledger.next_unfinished_batch(day)}
   old_day=self._daily_day
   self._daily_stop.set(); self._daily_task.cancel()
   try: await self._daily_task
   except asyncio.CancelledError: pass
   self._daily_task=None
   logger.info("Closed prior daily session day=%s before starting fresh day=%s",old_day,day)
  force_pin_a=os.getenv("AMAZON_FORCE_PIN_A","false").lower() in ("1","true","yes")
  if ledger.is_day_complete(day) and not force_pin_a: return {"status":"already_completed","day":day}
  if force_pin_a: logger.warning("AMAZON_FORCE_PIN_A active: reopening today's scheduler pass without modifying historical days.")
  orphaned=ledger.reclaim_orphaned_batches(day)
  if orphaned: logger.warning("Reclaimed orphaned batch ownership on wake: day=%s batches=%s",day,orphaned)
  ledger.reclaim_stale_processing(day)
  try:
   live=await list_boards(); specs,_=build_slot_specs(live)
   if specs: ledger.ensure_day(day,slots_spec=specs)
  except Exception as e: logger.warning("Fresh-day slot initialization deferred to batch execution: %s",e)
  self._daily_day=day;self._daily_stop.clear();self.status["daily_session"]={"running":True,"day":day,"started_at":datetime.now(timezone.utc).isoformat(),"completed_at":None,"next_batch":ledger.next_unfinished_batch(day)}
  self._daily_task=asyncio.create_task(self._daily_loop(enqueue,list_boards,wait_job,day,trigger_batch),name=f"amazon-daily-session-{day}")
  return {"status":"session_started","day":day,"next_batch":self.status["daily_session"]["next_batch"]}
 async def _daily_loop(self,enqueue,list_boards,wait_job,day,trigger_batch=None):
  try:
   while not self._daily_stop.is_set() and not ledger.is_day_complete(day):
    batch=ledger.next_unfinished_batch(day,max_batch=SLOT_COUNT//BATCH_SIZE)
    if batch is None: break
    wait_seconds=self.pinterest_circuit_wait_seconds()
    if wait_seconds>0:
     try: await asyncio.wait_for(self._daily_stop.wait(),timeout=wait_seconds)
     except asyncio.TimeoutError: pass
     continue
    # Two disjoint batches per wave; ledger owns each batch and slot.
    wave=[batch]
    if batch+1<=SLOT_COUNT//BATCH_SIZE: wave.append(batch+1)
    results=await asyncio.gather(*(self._run_batch_single(b,enqueue,list_boards,wait_job) for b in wave),return_exceptions=True)
    for b,result in zip(wave,results):
     if isinstance(result,Exception): logger.error("Batch %s failed: %s",b,result)
     elif result.get("status")!="completed": logger.warning("Batch %s returned %s",b,result.get("status"))
    if any(isinstance(r,Exception) or r.get("status")=="blocked" for r in results): break
    try: await asyncio.wait_for(self._daily_stop.wait(),timeout=SLOT_INTERVAL_SEC)
    except asyncio.TimeoutError: pass
   while not self._daily_stop.is_set() and not ledger.is_day_complete(day):
    slot=ledger.next_recovery_slot(day)
    if not slot:
     ledger.close_day(day,reason="final_recovery_complete");break
    if not ledger.claim_recovery_slot(day,int(slot["slot"])): continue
    ok=await self._process_slot(slot,enqueue,wait_job,day,recovery=True)
    if not ok: ledger.mark_slot(int(slot["slot"]),status="exhausted",day=day,error="final_recovery_exhausted")
  except asyncio.CancelledError: raise
  except Exception as e: logger.exception("Daily Amazon session failed: %s",e)
  finally:
   complete=ledger.is_day_complete(day)
   self.status["daily_session"]={"running":False,"day":day,"started_at":self.status.get("daily_session",{}).get("started_at"),"completed_at":datetime.now(timezone.utc).isoformat() if complete else None,"next_batch":ledger.next_unfinished_batch(day)}
   self._daily_task=None;self.status["current_batch"]=None
 async def stop_daily_session(self):
  self._daily_stop.set()
  if self._daily_task:
   self._daily_task.cancel()
   try: await self._daily_task
   except asyncio.CancelledError: pass
   self._daily_task=None
 def gate_status(self,live_boards=None):
  discovery_enabled=os.getenv("AMAZON_DISCOVERY_DISABLED","0").strip().lower() not in ("1","true","yes");ready=discovery_enabled and SCHEDULER_ENABLED;info=classify_live_boards(live_boards or []);reasons=[]
  if not SCHEDULER_ENABLED:reasons.append("AMAZON_SCHEDULER_ENABLED is false")
  if not discovery_enabled:reasons.append("AMAZON_DISCOVERY_DISABLED is enabled")
  if live_boards is not None and not info["scheduler_ready"]:reasons.append(f"Need {REQUIRED_PRIMARY_SLOTS} approved primary boards; have {info['primary_count']}")
  return {"credentials_present":discovery_enabled,"scheduler_enabled_flag":SCHEDULER_ENABLED,"mode":SCHEDULER_MODE,"source":"five_layer_amazon_discovery","amazon_api_credentials_present":amazon_credentials_present(),"board_info":info,"ready":ready and (live_boards is None or info["scheduler_ready"]),"blocking_reasons":reasons,"slot_interval_sec":SLOT_INTERVAL_SEC,"daily_target":SLOT_COUNT}
 async def start(self,*,enqueue,list_boards,wait_job=None):
  if SCHEDULER_MODE!="continuous":self.status.update({"mode":SCHEDULER_MODE,"running":False,"dormant_reason":"external_mode"});return
  if self._task and not self._task.done():return
  self._stop.clear();self._task=asyncio.create_task(self._loop(enqueue,list_boards,wait_job),name="amazon-scheduler")
 async def stop(self):
  self._stop.set()
  if self._task:
   self._task.cancel()
   try:await self._task
   except asyncio.CancelledError:pass
   self._task=None
  self.status["running"]=False
 async def _loop(self,enqueue,list_boards,wait_job):
  self.status["running"]=True
  try:
   while not self._stop.is_set():
    self.status["last_tick"]=datetime.now(timezone.utc).isoformat()
    try:await self._tick(enqueue,list_boards,wait_job)
    except asyncio.CancelledError:raise
    except Exception as e:logger.exception("Amazon scheduler tick error: %s",e)
    try:await asyncio.wait_for(self._stop.wait(),timeout=SLOT_INTERVAL_SEC)
    except asyncio.TimeoutError:pass
  finally:self.status["running"]=False
 async def _tick(self,enqueue,list_boards,wait_job):
  if is_dormant():self.status["dormant_reason"]="no_composio";return
  live=await list_boards();gate=self.gate_status(live)
  if not gate["ready"]:self.status["dormant_reason"]="; ".join(gate["blocking_reasons"]);return
  self.status["dormant_reason"]=None;specs,_=build_slot_specs(live)
  if not specs:return
  day=ledger.ensure_day(slots_spec=specs);ledger.reclaim_stale_processing(day)
  if ledger.is_day_complete(day):return
  slot=ledger.next_pending_slot(day)
  if slot and ledger.claim_slot(day,int(slot["slot"])):await self._process_slot(slot,enqueue,wait_job,day)
 def pinterest_circuit_wait_seconds(self):
  state=self.status.get("pinterest_circuit_breaker") or {};until=state.get("until")
  if not until:return 0
  try: remaining=max(0,int(float(until)-datetime.now(timezone.utc).timestamp()))
  except Exception:return 0
  if remaining<=0:self.status["pinterest_circuit_breaker"]={"active":False,"until":None,"cooldown_minutes":0};return 0
  return remaining
 def activate_pinterest_circuit(self,reason:str):
  previous=int((self.status.get("pinterest_circuit_breaker") or {}).get("cooldown_minutes") or 0);cooldown=PIN_BLOCK_COOLDOWN_MIN if previous<=0 else min(PIN_BLOCK_MAX_COOLDOWN_MIN,max(PIN_BLOCK_COOLDOWN_MIN,previous*2));until=datetime.now(timezone.utc).timestamp()+cooldown*60;self.status["pinterest_circuit_breaker"]={"active":True,"until":until,"cooldown_minutes":cooldown,"reason":reason[:500]};logger.warning("Pinterest circuit breaker ACTIVE for %s minutes: %s",cooldown,reason[:300])
 @staticmethod
 def is_pinterest_block_error(value:Any)->bool:
  text=str(value or "").lower();return any(m in text for m in ("pinterest rate limit exceeded","you've hit a block (pins)","you have hit a block (pins)","combat spam","rate limit block","too many requests"))
 async def run_batch(self,batch_index:int,enqueue,list_boards,wait_job):
  # Kaggle's notebook overrides the daily loop with a serial caller.
  # Run each adjacent pair together there; ledger leases prevent reprocessing.
  if os.path.isdir('/kaggle/working') and batch_index % 2 == 1 and batch_index < SLOT_COUNT // BATCH_SIZE:
   results=await asyncio.gather(self._run_batch_single(batch_index,enqueue,list_boards,wait_job),self._run_batch_single(batch_index+1,enqueue,list_boards,wait_job),return_exceptions=True)
   for result in results:
    if isinstance(result,BaseException): raise result
   return results[0]
  return await self._run_batch_single(batch_index,enqueue,list_boards,wait_job)
 async def _run_batch_single(self,batch_index:int,enqueue,list_boards,wait_job):
  if batch_index < 1 or batch_index > (SLOT_COUNT // BATCH_SIZE):raise ValueError(f"batch must be 1..{SLOT_COUNT // BATCH_SIZE}")
  live=await list_boards();gate=self.gate_status(live)
  if not gate["ready"]:
   self.status["dormant_reason"]="; ".join(gate["blocking_reasons"]);await send_failure_alert(batch=batch_index,reason="scheduler gate blocked",details="; ".join(gate["blocking_reasons"]));return {"status":"blocked","batch":batch_index,"reasons":gate["blocking_reasons"]}
  specs,_=build_slot_specs(live)
  if not specs:
   await send_failure_alert(batch=batch_index,reason="daily slot configuration unavailable");return {"status":"blocked","batch":batch_index,"reason":"daily slot configuration unavailable"}
  day=ledger.ensure_day(slots_spec=specs);logger.info("Amazon batch %s slot states=%s",batch_index,[(s.get("slot"),s.get("status")) for s in ledger.get_day_status(day).get("slots",[]) if int(s.get("slot") or 0) >= (batch_index-1)*BATCH_SIZE+1 and int(s.get("slot") or 0) <= batch_index*BATCH_SIZE]);owner=f"batch-{batch_index}-{uuid.uuid4().hex}";claim=ledger.try_begin_batch(day,batch_index,owner);wait_cycles=0
  while not claim["acquired"] and claim.get("status")=="busy" and wait_cycles<160:
   await asyncio.sleep(15);wait_cycles+=1;claim=ledger.try_begin_batch(day,batch_index,owner)
  if not claim["acquired"]:
   if claim.get("status") not in ("completed","running"):await send_failure_alert(batch=batch_index,reason=str(claim.get("status")),details=str(claim))
   return {"status":claim["status"],"batch":batch_index,"result_json":claim.get("result_json"),"active_batch":claim.get("active_batch")}
  self.status.update({"current_batch":batch_index,"dormant_reason":None});first=(batch_index-1)*BATCH_SIZE+1;last=first+BATCH_SIZE-1;successes=0;attempted=0;errors=[];slot_order=list(range(first,last+1));balance_meta={"available":False,"message":"Serial Pinterest board order is authoritative; board-count balancing is disabled."}
  try:
   for slot_no in slot_order:
    slot=ledger.next_pending_slot(day,slot_no,slot_no)
    if not slot:continue
    if not ledger.claim_slot(day,slot_no):continue
    attempted+=1;ok=await self._process_slot(slot,enqueue,wait_job,day)
    if ok:successes+=1
    else:errors.append({"slot":slot_no,"status":"failed_or_deferred"})
    if self.pinterest_circuit_wait_seconds()>0:
     for remaining in slot_order[slot_order.index(slot_no)+1:]:
      pending=ledger.next_pending_slot(day,remaining,remaining)
      if pending: ledger.claim_slot(day,remaining);ledger.mark_slot(remaining,status="deferred",day=day,error="pinterest_circuit_breaker_active")
     break
   status="completed" if attempted>0 and successes>=attempted and not errors else ("partial_failure" if successes>0 else "failed")
   result={"status":status,"day":day,"batch":batch_index,"attempted":attempted,"successes":successes,"errors":errors,"slots_required":attempted,"source":"five_layer_amazon_discovery","board_balance":{"available":balance_meta.get("available"),"state":balance_meta.get("state"),"spread":balance_meta.get("spread"),"message":balance_meta.get("message"),"slot_order":slot_order,"snapshot":balance_meta.get("snapshot")}}
   ledger.complete_batch(day,batch_index,owner,status=status,result_json=json.dumps(result,separators=(",",":")))
   if status!="completed":await send_failure_alert(batch=batch_index,reason=status,details=json.dumps(result))
   # Video is a sidecar checkpoint only. It never blocks, retries, or changes the Pinterest batch result.
   if batch_index in (2,4,6,8,10,12,14,16,18,20):
    try: asyncio.create_task(on_pinterest_batch_start(day,batch_index),name=f"video-checkpoint-{day}-batch-{batch_index}")
    except Exception as video_trigger_error: logger.warning("Video checkpoint scheduling failed for batch %s; Pinterest result unchanged: %s",batch_index,video_trigger_error)
   return result
  except Exception as e:
   logger.exception("Amazon batch %s failed",batch_index);ledger.complete_batch(day,batch_index,owner,status="failed",error=str(e)[:500]);await send_failure_alert(batch=batch_index,reason="unhandled batch exception",details=str(e));raise
  finally:self.status["current_batch"]=None
 async def _process_slot(self,slot,enqueue,wait_job,day,recovery=False):
  n=int(slot["slot"]);attempts=int(slot.get("replacement_attempts") or 0);exclude=set(ledger.historical_selected_asins(exclude_day=day,include_current_day=True))
  while attempts<MAX_REPLACEMENTS_PER_SLOT:
   async with _discovery_lock:
    exclude.update(ledger.historical_selected_asins(exclude_day=day,include_current_day=True))
    target_board_name=str(slot.get("target_board_name") or "Everything Else");target_board_id=str(slot.get("target_board_id") or "");logger.info("Amazon slot %s discovery attempt=%s board_serial=%s board=%s",n,attempts+1,slot.get("board_serial"),target_board_name);candidate=await discover_for_board(target_board_name,exclude_asins=exclude)
    if not candidate:logger.warning("Amazon slot %s produced no fresh candidate",n);ledger.mark_slot(n,status="exhausted",day=day,error="no_candidates",inc_replacement=True);return False
    candidate_asin=str(candidate.get("asin") or "").strip().upper()
    if not candidate_asin or candidate_asin in exclude:
     attempts+=1;logger.warning("DUPLICATE_ASIN_BLOCKED slot=%s asin=%s board=%s",n,candidate_asin,target_board_name);continue
    exclude.add(candidate_asin);url=candidate["affiliate_url"];logger.info("Amazon slot %s selected asin=%s board=%s recovery=%s",n,candidate_asin,target_board_name,recovery)
    ledger.mark_slot(n,status="processing",day=day,selected_asin=candidate_asin,selected_url=url,affiliate_url=url,inc_replacement=True)
   try:
    force_new_job=recovery or str(slot.get("status") or "") in ("failed_open","partial","deferred","exhausted","processing")
    result=await enqueue(url,target_board_id,target_board_name,force_new=force_new_job)
    logger.info("Amazon slot %s enqueue accepted board=%s job_id=%s status=%s force_new=%s",n,target_board_name,result.get("job_id"),result.get("status"),force_new_job)
   except Exception as e:attempts+=1;logger.exception("Amazon slot %s enqueue failed",n);ledger.mark_slot(n,status="failed_open",day=day,error=str(e)[:500]);continue
   job_id=result.get("job_id")
   if job_id and ledger.job_id_used(job_id,day=day,exclude_slot=n):
    logger.error("DUPLICATE_JOB_ID_BLOCKED slot=%s job_id=%s asin=%s",n,job_id,candidate_asin)
    ledger.mark_slot(n,status="exhausted",day=day,selected_asin=candidate_asin,selected_url=url,affiliate_url=url,job_id=job_id,pinterest_verified=False,error="duplicate_job_id_blocked")
    return False
   try:ledger.enqueue_video_job(day,(n-1)//BATCH_SIZE+1,n,candidate_asin,url,affiliate_url=url,title=candidate.get("title"),source="pinterest");logger.info("Video follower queued day=%s batch=%s slot=%s asin=%s",day,(n-1)//BATCH_SIZE+1,n,candidate_asin)
   except Exception as video_queue_error:logger.exception("Video follower queue failed for slot %s; Pinterest continues unaffected: %s",n,video_queue_error)
   initial_json=json.dumps(result,separators=(",",":"))
   if self.is_pinterest_block_error(initial_json):
    self.activate_pinterest_circuit(initial_json);ledger.mark_slot(n,status="deferred",day=day,error="pinterest_circuit_breaker_active",job_id=job_id);return False
   # The enqueue response normally acknowledges the job before Pinterest publishing finishes.
   # Never classify an accepted asynchronous job as failed until its final result is available.
   if str(result.get("status") or "")=="completed" and pinterest_target_verified(result):
    ledger.mark_slot(n,status="success",day=day,selected_asin=candidate_asin,selected_url=url,affiliate_url=url,pinterest_verified=True,job_id=job_id);return True
   if wait_job and job_id:
    logger.info("Amazon slot %s waiting for job_id=%s",n,job_id)
    try:
     final=await wait_job(job_id)
    except Exception as e:
     attempts+=1;logger.exception("Amazon slot %s wait failed job_id=%s",n,job_id);ledger.mark_slot(n,status="failed_open",day=day,job_id=job_id,error=str(e)[:500],inc_replacement=True);continue
    logger.info("Amazon slot %s job_id=%s finished status=%s",n,job_id,final.get("status"))
    final_result=final.get("result") or {}
    combined_error=json.dumps(final_result,separators=(",",":"))+" "+str(final.get("error") or "")
    if self.is_pinterest_block_error(combined_error):
     self.activate_pinterest_circuit(combined_error);ledger.mark_slot(n,status="deferred",day=day,job_id=job_id,error="pinterest_rate_or_spam_block");return False
    if pinterest_target_verified(final_result):
     ledger.mark_slot(n,status="success",day=day,selected_asin=candidate_asin,selected_url=url,affiliate_url=url,pinterest_verified=True,job_id=job_id);return True
    if str(final.get("status") or "")=="completed_partial" and pinterest_any_verified(final_result):
     ledger.mark_slot(n,status="partial",day=day,selected_asin=candidate_asin,selected_url=url,affiliate_url=url,pinterest_verified=True,job_id=job_id,error="partial_pinterest_publish");return False
    attempts+=1
    ledger.mark_slot(n,status="failed_open",day=day,job_id=job_id,error=str(final.get("error") or "pinterest_verification_failed")[:500],inc_replacement=True)
    try: registry.record_blocked(asin=candidate.get("asin"),product_url=url,affiliate_url=url,job_id=job_id,notes="no_verified_pin_published")
    except Exception: pass
    continue
   attempts+=1;ledger.mark_slot(n,status="failed_open",day=day,error="job_not_completed",inc_replacement=True)
  ledger.mark_slot(n,status="exhausted",day=day,error="replacement_limit_reached",inc_replacement=False);return False


# Single authoritative scheduler instance used by main.py and the FastAPI lifespan.
amazon_scheduler = AmazonScheduler()
