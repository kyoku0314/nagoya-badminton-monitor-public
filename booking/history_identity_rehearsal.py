"""Read official history twice; query rehearsal locks only. Never submit or unlock."""
import time
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo
from history import read_history_retry, norm
from stable_guard import StableGuard
from safety_controller import safety_config, preflight
from remote_guard_test import call, notify

def main():
    if not safety_config(): raise RuntimeError("UNSAFE_CONFIG")
    if datetime.now(ZoneInfo("Asia/Tokyo")).hour<8: raise RuntimeError("OFFICIAL_CLOSED")
    a,blocked=read_history_retry(include_eligibility=True)
    b,blocked2=read_history_retry(include_eligibility=True)
    captured=int(time.time()*1000)
    if not a or a!=b or blocked!=blocked2: raise RuntimeError("HISTORY_MISMATCH")
    keys=Counter((d,"".join(norm(v).split()),s) for d,v,s in a)
    results=Counter()
    for (day,venue,slot),count in sorted(a.items()):
        if int(time.time()*1000)-captured>120000: raise RuntimeError("STALE_HISTORY")
        if keys[(day,"".join(norm(venue).split()),slot)]!=1:
            results["ambiguous_name"]+=1
            continue
        # Official venue code is not exposed by the current history parser.
        # Do not treat the display-name hash as a verified official identity.
        results["official_id_unverified"]+=1
        if count>=4:
            results["cap_blocked"]+=1
            continue
        if count<0: raise RuntimeError("INVALID_COUNT")
        guard=StableGuard(day,venue,slot)
        status=guard.inspect(count)
        results[status]+=1
        # Exercise final controller using explicit local fixtures only.
        # Never forward real history to the synthetic /sync/observe endpoint.
        fixture=dict(complete=True,captured=captured,count=count)
        def local_only(action,body):
            if action not in ("/sync/observe","/sync/status"): raise RuntimeError("UNSAFE_ACTION")
            return dict(accepted=True,eligible=False,state=dict(captured=captured,count=count,frozen=status!="CLEAR_REHEARSAL_ONLY"))
        decision=preflight(fixture,local_only,lambda _:None)
        if decision.get("real_submit") is not False: raise RuntimeError("UNSAFE_DECISION")
        results["local_controller_"+decision["decision"]]+=1
    print("History sessions:",len(a),"results:",dict(results),flush=True)
    notify("🧪 真实预约记录只读演练｜"+str(len(a))+"个时段｜"+str(dict(results))+"｜官网唯一编号未核实｜未执行真实预约")
if __name__=="__main__":
    try: main()
    except Exception as exc:
        print("History identity rehearsal failed:",type(exc).__name__,flush=True)
        try: notify("⚠️ 真实记录身份演练失败｜"+type(exc).__name__+"｜未预约")
        except Exception: print("Discord alert failed",flush=True)
        raise SystemExit(1) from None
