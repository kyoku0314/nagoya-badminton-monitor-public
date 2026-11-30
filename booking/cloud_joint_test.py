"""Cloud-only synthetic integration; no official site or real submit adapter."""
import os, json
from pathlib import Path
from threading import Lock
from concurrent.futures import ThreadPoolExecutor
from remote_guard_test import call, notify
from smart_simulation import topup_controller

class Remote:
    def __init__(self, group):
        self.group = group
    def body(self, n):
        return {"id":f"test-{os.environ['GITHUB_RUN_ID']}{os.environ['GITHUB_RUN_ATTEMPT'].zfill(4)}{self.group:03d}{n}", "before":n}
    def begin(self,n):
        return call("/begin",self.body(n)).get("accepted") is True
    def confirm(self,n,fresh):
        return call("/verify",{**self.body(n),"ack":True,"observed":fresh}).get("accepted") is True
    def status(self,n):
        return call("/status",self.body(n)).get("state")

def check(ok, label):
    if not ok:
        raise RuntimeError(label)
    print("PASS",label,flush=True)

def run(initial, group, outcome="SUCCESS", free=8, remote=None):
    state=[initial,free]
    submissions=[]
    def submit():
        submissions.append(1)
        if outcome=="SUCCESS":
            state[0]+=1
            state[1]-=1
        return outcome
    result=topup_controller(lambda:state[0],lambda:state[1],submit,print,Lock(),4,remote=remote or Remote(group))
    return result,state[0],len(submissions)

def main():
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    check(cfg["mode"]=="OFF" and cfg["single_live_test_enabled"] is False and os.getenv("BOOKING_MODE")=="OFF" and os.getenv("BOOKING_SUBMIT")=="NO","safety switches")
    for n in range(6):
        check(run(n,n)==("DONE",max(n,4),max(0,4-n)),f"initial {n}")
    check(run(1,10,free=1)==("DONE",2,1),"limited availability")
    remote=Remote(11)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:Remote(11).begin(0),range(2)))
    check(sorted(results)==[False,True],"concurrent atomic lock")
    check(Remote(11).status(0)["phase"]=="pending","pending survives new adapter")
    check(run(0,11)==("STOP_UNVERIFIED",0,0),"pending blocks controller")
    check(not remote.confirm(0,0),"mismatched history cannot unlock")
    check(remote.confirm(0,1),"synthetic verified recovery")
    check(not Remote(11).begin(0),"confirmed identity cannot repeat")
    check(run(1,11,free=1)==("DONE",2,1),"next verified count can proceed")
    for group,outcome in [(12,"UNKNOWN"),(13,"FAILURE")]:
        check(run(0,group,outcome)==("STOP_UNVERIFIED",0,1),outcome)
        check(Remote(group).status(0)["phase"]=="pending","uncertain lock retained")
        check(run(0,group)==("STOP_UNVERIFIED",0,0),"no retry after uncertainty")
    class Offline:
        def begin(self,n):
            raise TimeoutError()
    check(run(0,14,remote=Offline())==("STOP_UNVERIFIED",0,0),"cloud unavailable fails closed")
    notify("🧪 云端联合模拟通过｜并发锁定、未知结果、4面上限、故障恢复｜未真实预约")
if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("Joint simulation failed:",type(exc).__name__,flush=True)
        try:
            notify("⚠️ 云端联合模拟失败｜未真实预约")
        except Exception:
            print("Discord notification failed",flush=True)
        raise SystemExit(1)
