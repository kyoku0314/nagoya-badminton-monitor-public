import os,json,time
from pathlib import Path
from remote_guard_test import call,notify

def check(ok,label):
    if not ok: raise RuntimeError(label)
    print("PASS",label,flush=True)
def main():
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    check(cfg["mode"]=="OFF" and cfg["single_live_test_enabled"] is False and os.getenv("BOOKING_MODE")=="OFF" and os.getenv("BOOKING_SUBMIT")=="NO","safety")
    suite="test-"+os.environ["GITHUB_RUN_ID"]+os.environ["GITHUB_RUN_ATTEMPT"].zfill(4)
    def invoke(action,day=1,count=2,**kw):
        body=dict(suite=suite,day=f"2099-01-{day:02}",venue="fixture-A",start=540,end=720,count=count,complete=True,captured=int(time.time()*1000)-1000,before=count,op="op-1")
        body.update(kw)
        return call(action,body)
    def observe(day=1,count=2,**kw):
        time.sleep(.03)
        return invoke("/sync/observe",day,count,**kw)
    def frozen(r,reason):
        return r["accepted"] and r["state"]["frozen"] and r["state"]["reason"]==reason and not r["eligible"]
    r=observe()
    check(r["accepted"] and not r["state"]["frozen"] and not r["eligible"],"baseline read-only")
    check(not observe(captured=int(time.time()*1000)-180000)["accepted"],"expired snapshot")
    check(not observe(captured=r["state"]["captured"])["accepted"],"replayed snapshot")
    check(not observe(complete=False)["accepted"],"incomplete history")
    check(frozen(observe(count=3),"MANUAL_CHANGE"),"manual increase")
    check(not invoke("/joint/begin",count=3)["accepted"],"freeze blocks joint begin")
    check(frozen(observe(count=3),"PREVIOUS_FREEZE"),"freeze persists")
    observe(day=2,count=3)
    check(frozen(observe(day=2,count=2),"MANUAL_CHANGE"),"manual decrease")
    check(invoke("/joint/begin",day=3,count=2)["accepted"],"synthetic pending")
    check(frozen(observe(day=3,count=2),"PENDING"),"pending freezes")
    check(invoke("/joint/begin",day=4,count=2)["accepted"],"fixture begin")
    check(invoke("/joint/verify",day=4,count=2,ack=True,observed=3)["accepted"],"fixture confirmed")
    check(frozen(observe(day=4,count=2),"LEDGER_MISMATCH"),"confirmed count mismatch")
    check(frozen(observe(day=5,count=4),"CAP"),"four court cap")
    check(invoke("/sync/status")["state"]["frozen"],"persistent state readback")
    notify("⚠️【模拟报警】官网记录变化/云端不一致已冻结｜离线联合测试通过｜未真实预约")
if __name__=="__main__":
    try: main()
    except Exception as e:
        print("FAIL",type(e).__name__,flush=True)
        try: notify("⚠️ 同步保护离线测试异常｜未真实预约")
        except Exception: print("Alert delivery failed",flush=True)
        raise SystemExit(1)
