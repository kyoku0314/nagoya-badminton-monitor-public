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
assert.equal((await call(4)).reason,"HISTORY_CHANGED");
assert.equal((await call(5,{sh:"8888"})).reason,"PENDING_OR_CONFLICT");
assert.equal((await call(6,{start:660,end:780})).reason,"PENDING_OR_CONFLICT");
assert.equal((await call(7,{start:720,end:900})).accepted,true);
console.log("PASS isolated worker: disabled, auth, input, concurrency, recovery, cap, overlaps, adjacent");
assert.deepEqual(await call(1,{},"check",{...env,SINGLE_ENABLED:"NO",GUARD:null}),{authenticated:true,enabled:false});
assert.equal((await req(1,{},"check",env,env.GUARD_TOKEN)).status,403);
assert.equal((await req(1,{},"check",{...env,GUARD_TOKEN:env.SINGLE_TOKEN})).status,403);

const closed={...env,SINGLE_ENABLED:"NO"};
const previous=structuredClone(store);
for(const [extra,phase] of [[{},"CONFIRMED"],[{sh:"8888"},"CONFLICT"],[{start:720,end:900},"PENDING"],[{start:900,end:1080},"EMPTY"]]){
 assert.deepEqual(await call(99,extra,"status",closed),{accepted:false,phase});
}
assert.deepEqual(store,previous);
assert.equal((await req(99,{},"status",closed,env.GUARD_TOKEN)).status,403);
assert.equal((await req(99,{},"begin",closed)).status,403);
console.log("PASS read-only status without lock mutation");
