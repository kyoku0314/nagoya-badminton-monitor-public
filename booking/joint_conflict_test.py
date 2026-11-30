"""Synthetic fixtures only; suite ID is reused across two independent runs."""
import os,json,re,sys,unicodedata
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from remote_guard_test import call,notify

ALIASES={"A体育館":"fixture-A","A体育馆":"fixture-A","B体育館":"fixture-B","B体育馆":"fixture-B"}
def venue_id(name):
    return ALIASES["".join(unicodedata.normalize("NFKC",name).split())]
def check(value,label):
    if not value: raise RuntimeError(label)
    print("PASS",label,flush=True)
def request(action,op=1,venue="A体育館",start=540,end=720,before=3,day="2099-01-01",**extra):
    return call("/joint/"+action,{"suite":"test-"+os.environ["SUITE_ID"],"day":day,"op":"op-"+str(op),"venue":venue_id(venue),"start":start,"end":end,"before":before,**extra})
def main():
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    check(cfg["mode"]=="OFF" and cfg["single_live_test_enabled"] is False and os.getenv("BOOKING_MODE")=="OFF" and os.getenv("BOOKING_SUBMIT")=="NO","safety")
    check(bool(re.fullmatch(r"[0-9]{1,30}",os.environ["SUITE_ID"])),"suite")
    check(venue_id("Ａ 体育館")==venue_id("A体育馆"),"fixture aliases")
    try: venue_id("UNKNOWN")
    except KeyError: print("PASS unknown venue rejected")
    else: raise RuntimeError("unknown venue accepted")
    if sys.argv[1]=="begin":
        check(request("status")["rows"]==[],"fresh suite")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda op:request("begin",op=op)["accepted"],[1,2]))
        check(sorted(results)==[False,True],"concurrent last court")
        check(len(request("status")["rows"])==1,"one persisted lock")
    elif sys.argv[1]=="verify":
        rows=request("status")["rows"]
        check(len(rows)==1 and rows[0]["phase"]=="pending","cross-run pending")
        op=int(rows[0]["op"].split("-")[1])
        check(not request("begin",op=3)["accepted"],"pending blocks")
        check(not request("verify",op=op,ack=True,observed=3)["accepted"],"uncertain remains")
        check(request("verify",op=op,ack=True,observed=4)["accepted"],"synthetic recovery")
        check(not request("begin",op=4,before=3)["accepted"],"stale count blocked")
        check(not request("begin",op=5,before=4)["accepted"],"cap blocked")
        check(not request("begin",op=6,venue="B体育館",start=660,end=780,before=0)["accepted"],"cross venue overlap")
        check(not request("begin",op=7,start=660,end=780,before=0)["accepted"],"same venue partial overlap")
        check(request("begin",op=8,venue="B体育館",start=720,end=900,before=0)["accepted"],"adjacent allowed")
        check(request("begin",op=9,venue="B体育館",start=540,end=720,before=0,day="2099-01-02")["accepted"],"different day allowed")
    else: raise RuntimeError("invalid phase")
    notify("🧪 云端冲突联合模拟通过｜"+sys.argv[1]+"｜未真实预约")
if __name__=="__main__":
    try: main()
    except Exception as exc:
        print("Joint conflict test failed:",type(exc).__name__,flush=True)
        raise SystemExit(1)
