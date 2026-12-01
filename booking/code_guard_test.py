import os,sys,time,re
from safety_controller import safety_config
from remote_guard_test import call,notify

def check(ok,label):
    if not ok: raise RuntimeError(label)
    print("PASS",label,flush=True)

def main():
    check(safety_config(),"safety")
    suite=os.environ["SUITE_ID"]
    check(bool(re.fullmatch(r"[0-9]{1,30}",suite)),"suite")
    def invoke(action="observe",count=2,**extra):
        time.sleep(.05)
        body=dict(suite="test-"+suite,day="2099-01-01",sh="0301",kyo="05",start=1080,end=1260,count=count,complete=True,captured=int(time.time()*1000)-1000)
        body.update(extra)
        return call("/code-test/"+action,body)
    if sys.argv[1]=="begin":
        check(invoke("status")["state"] is None,"fresh")
        r=invoke()
        check(r["accepted"] and not r["state"]["frozen"] and r["eligible"] is False,"baseline")
    elif sys.argv[1]=="verify":
        check(invoke("status")["state"]["count"]==2,"cross-run baseline")
        r=invoke(count=3)
        check(r["state"]["reason"]=="MANUAL_CHANGE","manual increase")
        check(invoke(count=3)["state"]["frozen"],"sticky freeze")
        check(invoke("status")["state"]["frozen"],"persistent freeze")
        check(invoke(sh="1401")["state"]["reason"]=="OVERLAP","overlap")
        check(invoke(day="2099-01-02",count=4)["state"]["reason"]=="CAP","cap")
        check(not invoke(complete=False)["accepted"],"incomplete")
        check(not invoke(captured=0)["accepted"],"stale")
    else: raise RuntimeError("phase")
    notify("🧪 编号锁模拟测试通过｜未真实预约")
if __name__=="__main__": main()
