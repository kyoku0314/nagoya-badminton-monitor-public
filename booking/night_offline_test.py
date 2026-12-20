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
from mobile_bridge import plan_days, exact_auto_snapshot, finish_night_tasks, shared_selftest, venue_priority, record_venue_probes, evidence_gaps, slot_evidence_plan, order_desktop_targets, desktop_probe_allowed, record_slot_probe

def slot_regression():
    from datetime import date
    night="18:00-21:00"; morning="09:00-12:00"
    east="東SC第1競技場"; mizuho="瑞穂アリーナ第1競技場"; showa="昭和SC第2競技場"
    today="2026-12-16"; future="2026-12-22"
    names=[("1401",east),("0261",mizuho),("1502",showa)]
    def evidence(name,facility,code,slot,stamp):
        return {"source":"sps04002","observed":stamp,"row":[future,name,facility,code,slot,name,"test"]}
    old=[evidence(east,"1401","05",night,"2026-12-15"),evidence(mizuho,"0261","11",night,"2026-12-14"),evidence(showa,"1502","02",morning,today)]
    anchors=[["1401",future,night,"05"],["1502",future,night,"05"]]
    verified={east+"|"+night:{"pair":["1401","05"],"verified_on":"2026-12-15","revoked":False}}
    wanted={(n,night) for n in (east,mizuho,showa)}
    plan=slot_evidence_plan(today,wanted,old,anchors,verified,names)
    assert plan[east+"|"+night]["reuse"]
    assert not plan[mizuho+"|"+night]["mobile_needed"] and plan[mizuho+"|"+night]["desktop_needed"]
    assert plan[showa+"|"+night]["mobile_needed"] and not plan[showa+"|"+night]["desktop_needed"]
    targets=[(future,n,night) for n in (east,showa,mizuho)]
    assert order_desktop_targets(targets,plan,{},today)[0][1]==mizuho
    snap={n:{"date":future,"venue":n,"time":night} for n in (east,mizuho,showa)}
    auto=json.dumps([future+"|"+n+"|"+night for n in (east,mizuho,showa)])
    cov={}
    assert plan_days(today,targets,old,cov,anchors,names,snap,now=20000,auto_targets=auto,verified=verified)==[future]
    assert not cov["_slot_evidence_state"][mizuho+"|"+night]["mobile_needed"]
    due={east+"|"+night:dict(verified[east+"|"+night],verified_on="2026-12-10")}
    renewal=slot_evidence_plan(today,{(east,night)},old,anchors,due,names)[east+"|"+night]
    assert renewal["renewal_due"] and renewal["mobile_needed"] and not renewal["reuse"]
    refreshed=old+[evidence(east,"1401","05",night,today)]
    renewal=slot_evidence_plan(today,{(east,night)},refreshed,anchors,due,names)[east+"|"+night]
    assert renewal["desktop_needed"] and not renewal["mobile_needed"]
    expired=slot_evidence_plan("2026-12-23",{(east,night)},old,anchors,verified,names)[east+"|"+night]
    assert expired["mobile_needed"] and not expired["reuse"]
    bad=anchors+[["1401",future,morning,"05"]]
    conflict=slot_evidence_plan(today,{(east,night)},old,bad,verified,names)[east+"|"+night]
    assert conflict["conflict"] and conflict["mobile_needed"] and conflict["desktop_needed"] and not conflict["reuse"]
    # An ambiguous facility name mapping may not be used to suppress verification.
    ambiguous=slot_evidence_plan(today,{(east,night)},old,anchors,verified,names+[("1401","OTHER")])[east+"|"+night]
    assert ambiguous["conflict"] and not ambiguous["reuse"]
    cov={}
    record_slot_probe(cov,today,showa,morning,"mobile")
    record_slot_probe(cov,today,east,night,"desktop")
    cov["_slot_desktop_attempt"]={mizuho+"|"+night:{"epoch":10000,"date":today},"天白SC第2競技場|"+night:{"epoch":10000,"date":today}}
    restored=json.loads(json.dumps(cov))
    assert showa+"|"+night not in restored["_slot_last_probe"]
    assert not desktop_probe_allowed(restored,today,mizuho,night,11799)
    assert desktop_probe_allowed(restored,today,mizuho,night,11800)
    assert desktop_probe_allowed(restored,today,mizuho,morning,11799)
    assert not desktop_probe_allowed(restored,today,"天白SC第2競技場",night,20000)
    assert not desktop_probe_allowed(restored,today,"天白SC第2競技場",morning,20000)
    print("PASS slot-specific independent gap planning, dynamic ordering, day-6 renewal, conflict and persisted cooldown")


def targeted_reuse_regression():
    import menu_identity
    from site_calendar import JST, query_days
    today=datetime.now(JST).date()
    stamp=today.isoformat()
    future=query_days(today,lead=3)[0].isoformat()
    night="18:00-21:00"; east="東SC第1競技場"; showa="昭和SC第2競技場"
    history={(future,east,night):1,(future,showa,night):1}
    old=[{"source":"sps04002","observed":stamp,"row":[future,east,"1401","05",night,east,"test"]}]
    record={east+"|"+night:{"pair":["1401","05"],"verified_on":(today-timedelta(days=1)).isoformat(),"revoked":False,"booking_authorized":False}}
    anchors=[["1401",future,night,"05"],["1502",future,night,"05"]]
    previous=os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.chdir(tmp)
            from monitor_identity_export import build as build_shared
            observed=datetime.now(JST)
            for filename,data in (("public_mobile_evidence.json",[]),("public_anchor_archive.json",anchors),("public_verified_history.json",record),
                                  ("public_monitor_identity.json",build_shared([old[0]["row"]],{future},observed)),
                                  ("public_vacancy_snapshot.json",build([{"date":future,"venue":east,"time":night}],{future},observed))):
                Path(filename).write_text(json.dumps(data))
            with patch("socket.socket",side_effect=AssertionError("network prohibited")), patch.object(menu_identity,"sync_playwright",side_effect=AssertionError("browser prohibited")), patch.object(menu_identity,"read_history_retry",return_value=history), patch.object(menu_identity,"notify"), patch.dict(os.environ,{"NIGHT_AUTO_TARGETS":json.dumps([future+"|"+east+"|"+night]),"SIMULATE_FINAL_HISTORY_TIMEOUT":"NO"}):
                assert menu_identity.targeted(history,{"venues":[]},set())==(0,2)
            rows=json.loads(Path("public_target_identity.json").read_text())
            assert all(not r["booking_authorized"] and not r["booking_identity_verified"] for r in rows)
            assert {r["status"] for r in rows}=={"WAIT_MOBILE_EVIDENCE","DAILY_REUSE_NO_LIVE_AVAILABILITY"}
            cov=json.loads(Path("public_probe_coverage.json").read_text())
            assert cov["_last_identity_savings"]["desktop_targets_reused"]==2
            assert cov["_last_identity_savings"]["shared_query_targets_saved"]==1
            assert cov["_slot_last_probe"][east+"|"+night]["mobile"]==stamp
            assert json.loads(Path("public_verified_history.json").read_text())==record
            assert json.loads(Path("public_anchor_archive.json").read_text())==anchors
        finally:
            os.chdir(previous)
    print("PASS production targeted desktop avoidance, no network, unchanged history and evidence")


def public_exact_regression():
    from contextlib import chdir
    import public_exact_probe as probe
    from site_calendar import JST
    from monitor_identity_export import build as make_shared
    day, venue, slot = "2026-12-24", "天白SC第2競技場", "18:00-21:00"
    row = [day, venue, "0702", "05", slot, venue, "天白区"]
    now = datetime(2026,12,18,22,9,tzinfo=JST)
    with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
        observed = make_shared([row],{day},now)
        probe.write(probe.SHARED,observed)
        assert not probe.current_night_target(venue,now)
        key = "|".join([day,"天白区",venue,slot])
        probe.write(Path("seen.json"),{key:{"observed_at":observed["observed"]}})
        assert probe.current_night_target(venue,now)==day
        assert not probe.current_night_target(venue,now+timedelta(minutes=31))
        assert not probe.current_night_target("天白SC第1競技場",now)
        assert probe.mobile_rows(day,venue,now)[2]=="monitor_artifact"
        form = dict(sisetu="0702",syumoku="024",rimd=day.replace("-",""),kyocd="05")
        cells = {(day,slot):dict(status="AVAILABLE",count=1,public_identities=[form])}
        def result():
            return next(r for r in probe.slot_report(day,venue,[row],"0702",cells) if r["slot"]==slot)
        assert result()["state"]=="PUBLIC_DUAL_MATCH"
        from mobile_bridge import current_public_probe
        today=now.date().isoformat()
        active=[{"row":row,"source":"sps04002","observed":today}]
        snap={"k":dict(date=day,venue=venue,time=slot)}
        raw=json.dumps(["|".join((day,venue,slot))])
        def candidate(cov, anchors=(), requested=raw, days=(day,), mobile=active):
            return current_public_probe(today,snap,requested,mobile,anchors,{},[("0702",venue)],
                                        days,cov,now.timestamp())
        assert candidate({})==((day,venue,slot),("0702","05"))
        assert not candidate({},requested='[]')
        assert not candidate({},days=[])
        assert not candidate({},mobile=[])
        assert not candidate({},mobile=[dict(active[0],observed="2026-12-17")])
        assert not candidate({},anchors=[["0702",day,slot,"02"]])
        prior=dict(sport="024",date=day,venue=venue,observed=now.isoformat(),mobile_rows=[row],
                   booking_authorized=False,desktop_state="EXACT_CALENDAR",desktop_facility="0702",
                   slots=json.loads(json.dumps([result()])))
        existing=[["0702",day,"15:00-18:00","11"]]
        cov={}
        merged=probe.import_previous(prior,venue,now,cov,existing,active)
        assert merged==existing+[["0702",day,slot,"05"]]
        assert not candidate(cov) and not candidate({},anchors=merged)
        assert probe.import_previous(prior,venue,now,cov,merged,active)==merged
        assert probe.import_previous(prior,venue,now,{},existing,[])==existing
        assert probe.import_previous(dict(prior,booking_authorized=True),venue,now,{},existing,active)==existing
        assert probe.import_previous(prior,venue,now+timedelta(days=1),{},existing,active)==existing
        assert "count" not in json.dumps(cov)
        cells[(day,slot)]["count"]=0
        assert result()["state"]!="PUBLIC_DUAL_MATCH"
        cells[(day,slot)]["count"]=1
        form["kyocd"]="02"
        assert result()["state"]=="PUBLIC_CONFLICT"
        cells.clear()
        assert result()["state"]=="MOBILE_ONLY"
        # Tomorrow is eligible for anonymous public evidence only.
        near,other="2026-12-19","中村SC第1競技場"
        nearrow=[near,other,"1001","05",slot,other,"中村区"]
        probe.write(probe.SHARED,make_shared([nearrow],{near},now))
        near_key="|".join([near,"中村区",other,slot])
        def plan(cov=None,anchors=(),moment=now):
            return probe.auto_plan(moment,cov or {},anchors,active)[0]
        with patch("socket.socket",side_effect=AssertionError("network prohibited")):
            assert not plan()
            probe.write(Path("seen.json"),{near_key:{"observed_at":now.isoformat()}})
            assert plan()==(near,other)
            assert not plan(anchors=[["1001",near,slot,"05"]])
            assert not plan(anchors=[["1001",near,slot,"02"]])
            assert not plan(moment=now+timedelta(minutes=31))
            assert not plan({"_connection_circuits":{"desktop":{"until":now.timestamp()+60}}})
            assert not plan({"_slot_desktop_attempt":{other+"|09:00-12:00":
                             {"date":today,"epoch":now.timestamp()-7200}}})
            probe.write(Path("seen.json"),{near_key:{"observed_at":(now-timedelta(minutes=1)).isoformat()}})
            assert not plan()
            ended=[today]+nearrow[1:]
            probe.write(probe.SHARED,make_shared([ended],{today},now))
            probe.write(Path("seen.json"),{near_key.replace(near,today):{"observed_at":now.isoformat()}})
            assert not plan()
        print("PASS anonymous same-run target, daily limit, stale time, expired slot and conflict")
    print("PASS current exact night probe, stale rejection, no inference and conflicts")


def supplemental_calendar_regression():
    """Run the real supplemental path through reconciliation with offline pages."""
    import menu_identity, public_identity, mobile_bridge, identity_reconcile
    from unittest.mock import MagicMock
    from contextlib import chdir, ExitStack
    from site_calendar import JST, query_days
    now=datetime.now(JST)
    day,extra=[d.isoformat() for d in query_days(now,lead=3)[:2]]
    venue,slot="昭和SC第1競技場","18:00-21:00"
    history={(day,venue,slot):1}
    with tempfile.TemporaryDirectory() as tmp, chdir(tmp), ExitStack() as stack:
        pw=MagicMock()
        page=pw.return_value.__enter__.return_value.chromium.launch.return_value.new_context.return_value.new_page.return_value
        from monitor_desktop import ENTRY
        page.url=page.goto.return_value.url=ENTRY
        page.goto.return_value.status=200
        page.expect_navigation.return_value.__enter__.return_value.value.status=200
        page.locator.return_value.locator.return_value.input_value.return_value="024"
        page.locator.return_value.locator.return_value.evaluate_all.side_effect=[
                item for d in (day,extra)
                for item in ([{"value":"1501","label":venue,"disabled":False}],[d[5:7]])]
        page.content.return_value="<html></html>"
        page.expect_navigation.return_value.__enter__.return_value.value.text.return_value=""
        page.screenshot.return_value=b""
        page.evaluate.return_value={}
        page.locator.return_value.inner_text.return_value=""
        stack.enter_context(patch("socket.socket",side_effect=AssertionError("network prohibited")))
        stack.enter_context(patch.object(menu_identity,"sync_playwright",pw))
        stack.enter_context(patch.object(menu_identity,"matrix_cells",side_effect=lambda p,d,h:{
            (d,slot):{"status":"NO_VACANCY","count":0}}))
        stack.enter_context(patch.object(public_identity,"extract",return_value=[]))
        stack.enter_context(patch.object(mobile_bridge,"cached_collect",return_value=[]))
        stack.enter_context(patch.object(identity_reconcile,"supplement_plan",return_value=[(extra,slot)]))
        stack.enter_context(patch.object(menu_identity,"read_history_retry",return_value=history))
        stack.enter_context(patch.object(menu_identity,"notify"))
        stack.enter_context(patch.dict(os.environ,{"NIGHT_AUTO_TARGETS":"","SIMULATE_FINAL_HISTORY_TIMEOUT":"NO"}))
        assert menu_identity.targeted(history,{"venues":[]},set())==(0,1)
        result=json.loads(Path("public_target_identity.json").read_text())
        assert len(result)==1 and result[0]["status"]=="NO_VACANCY",result
        assert not result[0]["booking_authorized"] and not result[0]["booking_identity_verified"]
        assert page.goto.call_count==2
        assert not json.loads(Path("public_verified_history.json").read_text())
    print("PASS Showa supplemental date list cannot replace slot conflict checks")


def mizuho_pilot_regression():
    from mobile_bridge import mizuho_public_probe
    d,n,s="2027-02-28","瑞穂アリーナ第1競技場","18:00-21:00"
    today="2026-12-16"
    old=[{"source":"sps04002","observed":today,"row":[d,n,"0261","05",s,n,"瑞穂区"]}]
    names=[("0261",n)]
    def plan(rows=old,anchors=(),verified=None,allowed=None,cov=None):
        return mizuho_public_probe(today,rows,anchors,verified or {},names,{d} if allowed is None else allowed,cov or {},20000)
    assert plan()==((d,n,s),("0261","05"))
    assert not plan(rows=[])
    assert not plan(allowed=set())
    assert not plan(rows=[dict(old[0],observed="2026-12-09")])
    assert not plan(anchors=[["0261",d,s,"05"]])
    assert not plan(anchors=[["0261",d,s,"11"]])
    assert not plan(cov={"_slot_desktop_attempt":{n+"|"+s:{"date":today,"epoch":19999}}})
    assert not plan(rows=old+[dict(old[0],row=[d,n,"0261","11",s,n,"瑞穂区"])])
    print("PASS exact Mizuho far-date public-only probe eligibility, conflict and cooldown")


def main():
    assert os.environ.get("BOOKING_MODE")=="OFF"
    assert os.environ.get("BOOKING_SUBMIT")=="NO"
    # Run the date-release regression in the existing offline CI entrypoint.
    subprocess.run([sys.executable, str(Path(__file__).with_name("test_site_calendar.py"))], check=True)
    subprocess.run([sys.executable, str(Path(__file__).with_name("test_monitor_updates.py"))], check=True)
    subprocess.run([sys.executable, str(Path(__file__).with_name("test_monitor_coverage.py"))], check=True)
    from monitor_identity_export import audit_selftest, audit_catalog
    audit_selftest()
    catalog=json.loads((Path(__file__).resolve().parent/"venue_catalog.json").read_text(encoding="utf-8"))
    audit=audit_catalog(catalog,datetime.now(timezone.utc).date())
    assert not audit["booking_authorized"]
    assert len(audit["venues"])==len(catalog["venues"])
    print("PASS full historical catalog audit and expiration safety")
    slot_regression()
    public_exact_regression()
    supplemental_calendar_regression()
    mizuho_pilot_regression()
    targeted_reuse_regression()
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
