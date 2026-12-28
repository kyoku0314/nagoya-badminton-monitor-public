import assert from "node:assert/strict";
import worker,{BookingGuard} from "./worker.js";
const store=new Map();
let tail=Promise.resolve();
const storage={transaction(fn){
 const result=tail.then(()=>fn({
  get:async k=>structuredClone(store.get(k)),
  put:async(k,v)=>store.set(k,structuredClone(v))
 }));
 tail=result.catch(()=>{});
 return result;
}};
const env={SINGLE_ENABLED:"YES",SINGLE_TOKEN:"simulated-only",GUARD_TOKEN:"test-only",
 GUARD:{idFromName:name=>name,get:name=>{
  assert.equal(name,"single-account-v1");
  return new BookingGuard({storage});
 }}};
const day=new Date(Date.now()+9*3600000+6*86400000).toISOString().slice(0,10);
const base={day,sh:"9999",kyo:"99",start:540,end:720,quantity:1,before:3,captured:Date.now()};
const req=(op,extra={},action="begin",config=env,token=env.SINGLE_TOKEN)=>worker.fetch(
 new Request("https://example.invalid/single/"+action,{method:"POST",
 headers:{Authorization:"Bearer "+token},
 body:JSON.stringify({...base,op:String(op).padStart(32,"0"),...extra})}),config);
const call=async(...args)=>(await req(...args)).json();
assert.equal((await req(1,{},"begin",{...env,SINGLE_ENABLED:"NO"})).status,403);
assert.equal((await req(1,{},"begin",env,env.GUARD_TOKEN)).status,403);
for(const extra of [{quantity:2},{before:4},{captured:1},{day:"2000-01-01"},{sh:"0000"}])
 assert.equal((await call(1,extra)).accepted,false);
const race=await Promise.all([call(1),call(2)]);
assert.equal(race.filter(x=>x.accepted).length,1);
const op=race.findIndex(x=>x.accepted)+1;
assert.equal((await call(op,{ack:true,observed:3},"verify")).accepted,false);
assert.equal((await call(3)).reason,"PENDING_OR_CONFLICT");
assert.equal((await call(op,{ack:true,observed:4},"verify")).phase,"confirmed");
assert.equal((await call(op)).reason,"DUPLICATE_OR_UNKNOWN");
assert.equal((await call(4)).reason,"MANUAL_CANCELLATION");
assert.equal((await call(5,{sh:"8888"})).reason,"PENDING_OR_CONFLICT");
assert.equal((await call(6,{start:660,end:780})).reason,"PENDING_OR_CONFLICT");
assert.equal((await call(7,{start:720,end:900})).accepted,true);
console.log("PASS isolated worker: disabled, auth, input, concurrency, recovery, cap, overlaps, adjacent");
assert.deepEqual(await call(1,{},"check",{...env,SINGLE_ENABLED:"NO",GUARD:null}),{authenticated:true,enabled:false});
assert.equal((await req(1,{},"check",env,env.GUARD_TOKEN)).status,403);
assert.equal((await req(1,{},"check",{...env,GUARD_TOKEN:env.SINGLE_TOKEN})).status,403);

const closed={...env,SINGLE_ENABLED:"NO"};
const previous=structuredClone(store);
for(const [extra,phase] of [[{},"SUPPRESSED"],[{sh:"8888"},"CONFLICT"],[{start:720,end:900},"PENDING"],[{start:900,end:1080},"EMPTY"]]){
 assert.equal((await call(99,extra,"status",closed)).phase,phase);
}
assert.deepEqual(store,previous);
assert.equal((await req(99,{},"status",closed,env.GUARD_TOKEN)).status,403);
assert.equal((await req(99,{},"begin",closed)).status,403);
console.log("PASS read-only status without lock mutation");

const ts=Date.now();
const slot={start:1080,end:1260,before:0,captured:ts-30000};
assert.equal((await call(110,slot)).accepted,true);
const proof={...slot,previous:1,observed:0,complete:true,confirmedCancellation:true,
 noDispatch:true,from:ts-31000,until:ts-29000,previousAt:ts-20000,captured:ts};
for(const bad of [{complete:false},{previous:0},{previousAt:ts},{observed:1},{confirmedCancellation:false}]){
 assert.equal((await call(111,{...proof,...bad},"suppress",closed)).reason,"UNVERIFIED_DECREASE");
}
assert.equal((await req(111,proof,"suppress",closed,env.GUARD_TOKEN)).status,403);
for(let i=0;i<2;i++) assert.equal((await call(111,proof,"suppress",closed)).phase,"SUPPRESSED");
assert.deepEqual(await call(112,slot,"status",closed),{accepted:false,phase:"SUPPRESSED",retired:true});
assert.equal((await call(113,slot)).reason,"MANUAL_CANCELLATION");
assert.equal((await call(114,{...slot,sh:"8888"},"status",closed)).phase,"EMPTY");
assert.equal((await call(115,{...slot,start:1260,end:1320})).accepted,true);
assert.equal((await call(116,{...proof,start:1260,end:1320,from:ts-90000,until:ts-80000},"suppress",closed)).phase,"SUPPRESSED");
assert.equal((await call(117,{...slot,start:1260,end:1320},"status",closed)).retired,false);
console.log("PASS cancellation hold, stale evidence, scope, repeat safety and reviewed retirement");

const automatic={...closed,AUTO_ENABLED:"YES"};
const autoRequest=(path,config=automatic,token=env.SINGLE_TOKEN,extra={})=>worker.fetch(
 new Request("https://example.invalid/single/"+path,{method:"POST",
 headers:{Authorization:"Bearer "+token,"X-Booking-Mode":"scheduled"},
 body:JSON.stringify({...base,start:360,end:540,captured:Date.now(),op:"a".repeat(32),before:0,...extra})}),config);
assert.equal((await autoRequest("begin",closed)).status,403);
assert.equal((await autoRequest("begin",automatic,env.GUARD_TOKEN)).status,403);
assert.equal((await req(121,{},"begin",automatic)).status,403);
assert.equal((await (await autoRequest("check")).json()).enabled,true);
assert.equal((await (await autoRequest("begin")).json()).accepted,true);
assert.equal((await (await autoRequest("begin")).json()).accepted,false);
console.log("PASS scheduled mode, manual isolation and duplicate rejection");

for (const before of [1,2,3]) {
 const result=await autoRequest("begin",automatic,env.SINGLE_TOKEN,
  {before,op:"b".repeat(32),start:60,end:120});
 assert.equal((await result.json()).reason,"SLOT_OCCUPIED");
}
const auto=async (path,extra)=>(await autoRequest(path,automatic,env.SINGLE_TOKEN,extra)).json();
assert.equal((await auto("verify",{ack:true,observed:1})).phase,"confirmed");
assert.equal((await auto("begin",{op:"c".repeat(32),before:1})).accepted,false);
assert.equal((await auto("begin",{op:"d".repeat(32),sh:"8888"})).accepted,false);
assert.equal((await auto("begin",{op:"e".repeat(32),start:60,end:120})).accepted,true);
console.log("PASS scheduled zero baseline, no top-up, other venue blocked, independent time allowed");
