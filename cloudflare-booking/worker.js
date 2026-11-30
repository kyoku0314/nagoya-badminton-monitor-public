export default {
 async fetch(req, env) {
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
}
