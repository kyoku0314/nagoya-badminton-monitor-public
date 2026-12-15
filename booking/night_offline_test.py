"""Offline integration of production gate, snapshot and mobile planner."""
import json, os, sys, tempfile, threading, subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from night_trigger import eligible, selftest, recheck, validate_state
from public_snapshot import build, read_candidate
from mobile_bridge import plan_days, exact_auto_snapshot, finish_night_tasks, shared_selftest, venue_priority, record_venue_probes, evidence_gaps

def main():
    assert os.environ.get("BOOKING_MODE")=="OFF"
    assert os.environ.get("BOOKING_SUBMIT")=="NO"
    # Run the date-release regression in the existing offline CI entrypoint.
    subprocess.run([sys.executable, str(Path(__file__).with_name("test_site_calendar.py"))], check=True)
    now=datetime(2026,12,8,1,tzinfo=timezone.utc)
    today="2026-12-08"
    row={"date":"2026-12-12","venue":"東SC第1競技場","time":"18:00-21:00"}
    other=dict(row,date="2026-12-13",venue="昭和SC第1競技場")
    key="2026-12-12|東SC第1競技場|18:00-21:00"
    with tempfile.TemporaryDirectory() as tmp, patch("socket.socket",side_effect=AssertionError("network prohibited")):
        p=Path(tmp)/"snapshot.json"
        p.write_text(json.dumps(build([row,other,row],{row["date"],other["date"]},now)))
        rows=read_candidate(p,now)
        selftest()
        shared_selftest()
        verified={"昭和SC第1競技場|18:00-21:00":{"verified_on":today,"revoked":False}}
        keys,reason=eligible(rows,{},now,verified)
        assert keys==[key] and reason=="TARGET"
        cov={}
        assert plan_days(today,[],[],cov,[],snapshot=rows,now=now.timestamp(),auto_targets=json.dumps(keys))==[row["date"]]
        assert len(exact_auto_snapshot(rows,json.dumps(keys)))==1
        assert len(cov["_night_tasks"])==1
        finish_night_tasks(cov,{row["date"]:"failed"},[],now.timestamp())
        assert not plan_days(today,[],[],cov,[],snapshot=rows,now=now.timestamp()+1,auto_targets=json.dumps(keys))
        evidence={"source":"sps04002","observed":today,"row":[row["date"],row["venue"],"1401","05",row["time"],row["venue"],"東区"]}
        confirmed={row["venue"]+"|"+row["time"]:{"verified_on":today,"revoked":False,"pair":["1401","05"]}}
        assert not plan_days(today,[],[evidence],{},[],snapshot=rows,now=now.timestamp(),auto_targets=json.dumps([key]),verified=confirmed)
        assert venue_priority(row["venue"],{},today)>venue_priority(other["venue"],{},today)
        anchors=[("1401",row["date"],row["time"],"05")]
        gaps=evidence_gaps(today,[evidence],anchors,confirmed,[("1401",row["venue"])])
        assert gaps[row["venue"]]["historical"]
        assert gaps[other["venue"]]["mobile"]==0
        restored_gaps=json.loads(json.dumps({"_venue_evidence_gaps":gaps}))
        assert venue_priority(other["venue"],restored_gaps,today)>venue_priority(row["venue"],restored_gaps,today)
        conflict=evidence_gaps(today,[evidence],anchors+[("1401",row["date"],row["time"],"11")],confirmed,[("1401",row["venue"])])
        assert conflict[row["venue"]]["conflict"] and not conflict[row["venue"]]["historical"]
        print("PASS evidence gap priority and conflict exclusion")
        cov2={}
        record_venue_probes(cov2,today,[evidence["row"]],{row["date"]:"failed"})
        assert not cov2["_venue_last_probe"]
        record_venue_probes(cov2,today,[evidence["row"]],{row["date"]:"ok"})
        restored=json.loads(json.dumps(cov2))
        assert restored["_venue_last_probe"][row["venue"]]==today
        assert venue_priority(row["venue"],restored,today)<venue_priority(row["venue"],{},today)
        print("PASS venue observation persistence across restored state")
        print("PASS verified evidence exclusion and venue priority")
        print("PASS exact target transfer and failed-task cooldown")
        state={"last":now.timestamp(),"targets":{key:now.timestamp()}}
        statefile=Path(tmp)/"state.json"
        statefile.write_text(json.dumps(state))
        assert not eligible(rows,json.loads(statefile.read_text()),now+timedelta(minutes=29),verified)[0]
        assert not eligible(rows,{"targets":state["targets"]},now+timedelta(minutes=29),verified)[0]
        assert eligible(rows,state,now+timedelta(minutes=30),verified)[0]==[key]
        print("PASS persisted cooldown and per-target dedup")
        lock=threading.Lock()
        statefile.write_text("{}")
        def attempt(_):
            with lock:
                keys,_=eligible(rows,json.loads(statefile.read_text()),now,verified)
                if keys: statefile.write_text(json.dumps({"last":now.timestamp(),"targets":{k:now.timestamp() for k in keys}}))
                return bool(keys)
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sum(pool.map(attempt,range(8)))==1
        print("PASS simulated serialized concurrent gate (8 contenders)")
        for when in (now+timedelta(minutes=31),now-timedelta(seconds=1)):
            try: read_candidate(p,when)
            except ValueError: pass
            else: raise AssertionError("invalid snapshot accepted")
        for raw in ("{}", "not-json"):
            try: exact_auto_snapshot(rows,raw)
            except ValueError: pass
            else: raise AssertionError("invalid target accepted")
        assert not plan_days(today,[],[],{},[],snapshot={},now=now.timestamp(),auto_targets=json.dumps([key]))
        assert recheck(p,json.dumps([key]),now)==[key]
        for raw,when in ((json.dumps([key]),now+timedelta(minutes=31)),("[]",now),(json.dumps(["wrong"]),now)):
            try: recheck(p,raw,when)
            except ValueError: pass
            else: raise AssertionError("recheck accepted invalid target")
        assert eligible(rows,{"sources":{"123":now.timestamp()}},now+timedelta(hours=1),source="123")==([],"SOURCE_REPLAY")
        for bad in ({"last":float("nan")},{"last":now.timestamp()+1},{"last":-1}):
            try: validate_state(bad,now)
            except ValueError: pass
            else: raise AssertionError("bad cooldown accepted")
        print("PASS source replay, cooldown validation and second snapshot check")
        print("PASS stale/future snapshot and malformed target fail closed")
    print("OFFLINE NIGHT END TO END PASSED")

if __name__=="__main__": main()
