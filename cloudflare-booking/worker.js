export default {
 async fetch(req, env) {
  const path=new URL(req.url).pathname;
  if (path.startsWith("/single/")) {
   if (req.method!=="POST" || !env.SINGLE_TOKEN ||
       env.SINGLE_TOKEN===env.GUARD_TOKEN || req.headers.get("Authorization")!=="Bearer "+env.SINGLE_TOKEN)
    return new Response("Disabled",{status:403});
   const scheduled=req.headers.get("X-Booking-Mode")==="scheduled";
   const enabled=scheduled?env.AUTO_ENABLED==="YES":env.SINGLE_ENABLED==="YES";
   if (path==="/single/check")
    return Response.json({authenticated:true,enabled},{headers:{"Cache-Control":"no-store"}});
   if (path!=="/single/status" && path!=="/single/suppress" && !enabled) return new Response("Disabled",{status:403});
   return env.GUARD.get(env.GUARD.idFromName("single-account-v1")).fetch(req);
  }
  if (!env.GUARD_TOKEN || req.headers.get("Authorization") !== "Bearer "+env.GUARD_TOKEN) return new Response("Unauthorized",{status:401});
  if (req.method !== "POST") return new Response("Method",{status:405});
  return env.GUARD.get(env.GUARD.idFromName("offline-test-only")).fetch(req);
 }
};
export class BookingGuard {
 constructor(ctx) { this.ctx=ctx; }
 async fetch(req) {
  const action=new URL(req.url).pathname;
  let b;
  try { b=await req.json(); } catch { return new Response("Bad JSON",{status:400}); }
  if (action.startsWith("/single/")) return this.single(action,b,req.headers.get("X-Booking-Mode")==="scheduled");
  if (action.startsWith("/code-test/")) return this.codeTest(action,b);
  if (action.startsWith("/sync/")) return this.reconcile(action,b);
  if (action.startsWith("/joint/")) return this.joint(action,b);
  if (!/^test-[0-9]+$/.test(b.id||"")) return new Response("Test ID required",{status:400});
  const result=await this.ctx.storage.transaction(async tx=>{
   const key="test:"+b.id;
   const old=await tx.get(key);
   if(action==="/status") return {state:old||null};
   if(action==="/begin"){
    if(old) return {accepted:false,state:old};
    if(!Number.isInteger(b.before)||b.before<0||b.before>=4) return {accepted:false};
    const state={phase:"pending",before:b.before};
    await tx.put(key,state);
    return {accepted:true,state};
   }
   if(action==="/verify" && old?.phase==="pending" && b.ack===true && b.observed===old.before+1){
    const state={...old,phase:"confirmed"};
    await tx.put(key,state);
    return {accepted:true,state};
   }
   return {accepted:false,state:old||null};
  });
  return Response.json(result);
 }
 async single(action,b,scheduled) {
  // A pending operation never expires into permission to resubmit.
  const deny=reason=>({accepted:false,reason});
  const valid=(s,pattern)=>typeof s==="string" && pattern.test(s);
  const now=Date.now();
  if (!valid(b?.day,/^\d{4}-\d{2}-\d{2}$/) || !valid(b.op,/^[a-f0-9]{32}$/) ||
      !valid(b.sh,/^\d{4}$/) || b.sh==="0000" || !valid(b.kyo,/^\d{2}$/) ||
      !Number.isInteger(b.start)||!Number.isInteger(b.end)||b.start<0||b.start>=b.end||b.end>1440||
      !Number.isInteger(b.before)||b.before<0||b.before>=4||b.quantity!==1||
      !Number.isSafeInteger(b.captured)||b.captured>now+2000||now-b.captured>120000)
   return Response.json(deny("INVALID"));
  const day=Date.parse(b.day+"T00:00:00Z");
  if (!Number.isFinite(day)||new Date(day).toISOString().slice(0,10)!==b.day)
   return Response.json(deny("DATE"));
  const key="single:v1:"+b.day;
  return Response.json(await this.ctx.storage.transaction(async tx=>{
   const rows=(await tx.get(key))??[];
   const same=r=>r.sh===b.sh&&r.kyo===b.kyo&&r.start===b.start&&r.end===b.end;
   // A verified cancellation can only restrict access. Retain the original
   // operation for audit, and never turn a timeout into permission to retry.
   const holdKey=key+":hold:"+[b.sh,b.kyo,b.start,b.end].join(":");
   const hold=await tx.get(holdKey);
   if(action==="/single/suppress"){
    if(b.complete!==true || b.confirmedCancellation!==true ||
       !Number.isInteger(b.previous) || b.previous<=b.before || b.previous>4 ||
       !Number.isSafeInteger(b.previousAt) || b.previousAt>=b.captured ||
       b.previousAt<=0 || b.observed!==b.before)
     return deny("UNVERIFIED_DECREASE");
    if(!hold){
     await tx.put(holdKey,{captured:b.captured,previousAt:b.previousAt});
     // Only a reviewed, known unsent operation can be retired. The slot stays held.
     const pending=rows.filter(r=>same(r)&&r.phase==="pending");
     if(b.noDispatch===true && pending.length===1 && pending[0].before===b.before &&
        pending[0].captured<b.previousAt && Number.isSafeInteger(b.from) &&
        Number.isSafeInteger(b.until) && b.from<=pending[0].captured &&
        pending[0].captured<=b.until && b.until<b.previousAt && b.until-b.from<=180000){
      pending[0].phase="retired_unsent";
      await tx.put(key,rows);
     }
    }
    return {accepted:false,phase:"SUPPRESSED"};
   }
   if(hold){
    if(action==="/single/status") return {accepted:false,phase:"SUPPRESSED",
       retired:rows.some(r=>same(r)&&r.phase==="retired_unsent")};
    return deny("MANUAL_CANCELLATION");
   }
   if(action==="/single/status"){
    const overlaps=rows.filter(r=>r.phase!=="retired_unsent"&&r.start<b.end&&b.start<r.end);
    const phase=overlaps.some(r=>!same(r))?"CONFLICT":
     overlaps.some(r=>r.phase!=="confirmed")?"PENDING":overlaps.length?"CONFIRMED":"EMPTY";
    return {accepted:false,phase};
   }
   const old=rows.find(r=>r.op===b.op);
   if(action==="/single/verify"){
    if(!old||!same(old)||old.phase!=="pending"||old.before!==b.before||
       b.ack!==true||b.observed!==old.before+1||b.captured<old.captured)
     return deny("UNVERIFIED");
    old.phase="confirmed";
    await tx.put(key,rows);
    return {accepted:true,phase:"confirmed",op:b.op};
   }
   if(action!=="/single/begin"||old) return deny("DUPLICATE_OR_UNKNOWN");
   // Only a newly opened interval is eligible. Verify/status for older
   // operations must remain readable, including pre-migration pending work.
   if(scheduled && b.before!==0) return deny("SLOT_OCCUPIED");
   const days=day/86400000-Math.floor((now+9*3600000)/86400000);
   if(days<3||days>=30) return deny("OUTSIDE_WINDOW");
   const overlap=rows.filter(r=>r.phase!=="retired_unsent"&&r.start<b.end&&b.start<r.end);
   if(overlap.some(r=>!same(r)||r.phase!=="confirmed")) return deny("PENDING_OR_CONFLICT");
   if(overlap.some(r=>r.before+1>b.before)){
    await tx.put(holdKey,{captured:b.captured,reason:"OBSERVED_DECREASE"});
    return deny("MANUAL_CANCELLATION");
   }
   if(overlap.length && Math.max(...overlap.map(r=>r.before+1))!==b.before)
    return deny("HISTORY_CHANGED");
   const {op,sh,kyo,start,end,before,captured}=b;
   rows.push({op,sh,kyo,start,end,before,captured,phase:"pending"});
   await tx.put(key,rows);
   return {accepted:true,phase:"pending",op};
  }));
 }
 async codeTest(action,b) {
  // Isolated synthetic namespace, never accepts actual reservation dates.
  if(!/^test-[0-9]{1,30}$/.test(b?.suite||"") || !/^2099-01-(0[1-9]|[12][0-9]|3[01])$/.test(b.day||"") || !/^\d{4}$/.test(b.sh||"") || !/^\d{2}$/.test(b.kyo||"") || !Number.isInteger(b.start)||!Number.isInteger(b.end)||b.start<0||b.end>1440||b.start>=b.end) return new Response("Synthetic identity required",{status:400});
  const key="code-test:v1:"+b.suite+":"+b.day;
  return Response.json(await this.ctx.storage.transaction(async tx=>{
   const rows=await tx.get(key)||[];
   const old=rows.find(r=>r.sh===b.sh&&r.kyo===b.kyo&&r.start===b.start&&r.end===b.end);
   if(action==="/code-test/status") return {state:old||null,eligible:false};
   if(action!=="/code-test/observe"||b.complete!==true||!Number.isInteger(b.count)||b.count<0||b.count>100||!Number.isSafeInteger(b.captured)||b.captured>Date.now()||Date.now()-b.captured>120000||(old&&b.captured<=old.captured)) return {accepted:false,eligible:false};
   const conflict=rows.some(r=>r!==old&&r.start<b.end&&b.start<r.end);
   const reason=old?.frozen?"PREVIOUS_FREEZE":conflict?"OVERLAP":old&&old.count!==b.count?"MANUAL_CHANGE":b.count>=4?"CAP":null;
   const state={sh:b.sh,kyo:b.kyo,start:b.start,end:b.end,count:b.count,captured:b.captured,frozen:!!reason,reason};
   if(!old&&rows.length>=128) return {accepted:false,eligible:false};
   if(old) rows[rows.indexOf(old)]=state; else rows.push(state);
   await tx.put(key,rows);
   return {accepted:true,state,eligible:false};
  }));
 }
 async joint(action,b) {
  // Synthetic fixtures only. No official booking endpoint or credentials.
  if (!/^test-[0-9]{1,30}$/.test(b?.suite||"") || !/^2099-01-(0[1-9]|[12][0-9]|3[01])$/.test(b.day||""))
   return new Response("Synthetic suite required",{status:400});
  const key="joint:v1:"+b.suite+":"+b.day;
  const result=await this.ctx.storage.transaction(async tx=>{
   const rows=await tx.get(key)||[];
   if(action==="/joint/status") return {rows};
   const deny=reason=>({accepted:false,reason});
   if(!["/joint/begin","/joint/verify"].includes(action)) return deny("UNKNOWN_ACTION");
   if(!/^op-[0-9]{1,12}$/.test(b.op||"") || !["fixture-A","fixture-B"].includes(b.venue) ||
      !Number.isInteger(b.start)||!Number.isInteger(b.end)||b.start<0||b.end>1440||b.start>=b.end ||
      !Number.isInteger(b.before)||b.before<0||b.before>=4) return deny("INVALID");
   const old=rows.find(r=>r.op===b.op);
   if(action==="/joint/verify"){
    if(!old||old.phase!=="pending"||old.venue!==b.venue||old.start!==b.start||old.end!==b.end||old.before!==b.before||b.ack!==true||b.observed!==old.before+1) return deny("UNVERIFIED");
    old.phase="confirmed";
    await tx.put(key,rows);
    return {accepted:true};
   }
   const sync=await tx.get("sync:v1:"+b.suite+":"+b.day);
   if(sync && (sync.frozen || Date.now()-sync.captured>120000)) return deny("SYNC_FROZEN_OR_STALE");
   if(sync && (b.venue!=="fixture-A"||b.start!==540||b.end!==720||b.before!==sync.count)) return deny("SYNC_MISMATCH");
   if(old) return deny("DUPLICATE");
   const overlap=rows.filter(r=>r.start<b.end&&b.start<r.end);
   if(overlap.some(r=>r.phase==="pending")) return deny("PENDING");
   if(overlap.some(r=>r.venue!==b.venue||r.start!==b.start||r.end!==b.end)) return deny("CONFLICT");
   const count=overlap.length?Math.max(...overlap.map(r=>r.before+1)):b.before;
   if(count!==b.before) return deny("STALE_HISTORY");
   if(count>=4) return deny("CAP");
   if(rows.length>=128) return deny("SUITE_LIMIT");
   rows.push({op:b.op,venue:b.venue,start:b.start,end:b.end,before:b.before,phase:"pending"});
   await tx.put(key,rows);
   return {accepted:true};
  });
  return Response.json(result);
 }
 async reconcile(action,b) {
  if(!/^test-[0-9]{1,30}$/.test(b?.suite||"")||!/^2099-01-(0[1-9]|[12][0-9]|3[01])$/.test(b.day||"")) return new Response("Synthetic only",{status:400});
  const key="sync:v1:"+b.suite+":"+b.day, ledger="joint:v1:"+b.suite+":"+b.day;
  const now=Date.now();
  return Response.json(await this.ctx.storage.transaction(async tx=>{
   const old=await tx.get(key)||null;
   const rows=await tx.get(ledger)||[];
   if(action==="/sync/status") return {state:old,eligible:false};
   if(action!=="/sync/observe") return {accepted:false,reason:"UNKNOWN_ACTION"};
   if(b.complete!==true||!Number.isSafeInteger(b.captured)||b.captured>now||now-b.captured>120000|| (old&&b.captured<=old.captured))
    return {accepted:false,reason:"STALE_OR_INCOMPLETE",eligible:false};
   if(!Number.isInteger(b.count)||b.count<0||b.count>100||b.venue!=="fixture-A"||b.start!==540||b.end!==720) return {accepted:false,reason:"INVALID",eligible:false};
   const relevant=rows.filter(r=>r.start<720&&540<r.end);
   const confirmed=relevant.filter(r=>r.phase==="confirmed"&&r.venue===b.venue&&r.start===540&&r.end===720);
   const expected=confirmed.length?Math.max(...confirmed.map(r=>r.before+1)):null;
   const reason=old?.frozen?"PREVIOUS_FREEZE":relevant.some(r=>r.phase==="pending")?"PENDING":relevant.some(r=>r.venue!==b.venue||r.start!==540||r.end!==720)?"CONFLICT":expected!==null&&b.count!==expected?"LEDGER_MISMATCH":old&&old.count!==b.count?"MANUAL_CHANGE":b.count>=4?"CAP":null;
   const state={captured:b.captured,count:b.count,frozen:!!reason,reason};
   await tx.put(key,state);
   return {accepted:true,state,eligible:false};
  }));
 }
}
