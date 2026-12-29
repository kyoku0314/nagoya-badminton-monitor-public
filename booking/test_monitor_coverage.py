"""Public data only. No live browser, network, Discord or account access."""
import csv
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import monitor_coverage as cov
import monitor_desktop as desktop
import public_exact_probe as exact
from site_calendar import JST

NOW = datetime(2026,12,20,19,31,12,tzinfo=JST)
T = int(NOW.timestamp())
DAY, HOLIDAY, NIGHT = "2026-12-23","2027-02-11","18:00-21:00"
A, B = desktop.SHOWA
AREA = desktop.TARGETS[A]
ROW = [DAY, AREA, A, NIGHT]
SEEN = {"a": dict(zip(("date","area","venue","time"), ROW))}


def health(*, listed=(), pending=(), days=1):
    return dict(started_at=T-300,timestamp=T,planned=days,confirmed=days,deferred_dates=[],
                slot_audit=dict(listed=list(listed),pending=list(pending),report_sent=True))


def evidence(reason="confirmed_matching"):
    return {DAY:dict(at=T-110,reason=reason)}


def probe(status="NO_VACANCY",count=0,at=T-30):
    return {A:dict(state="EVIDENCE",at=at,dates={DAY:{NIGHT:dict(status=status,count=count)}})}


class MatrixTests(unittest.TestCase):
    def test_workday_weekend_holiday_elapsed_and_extra(self):
        days=[DAY,"2026-12-26",HOLIDAY,"2026-12-20"]
        h=health(days=len(days),listed=[ROW,[DAY,AREA,A,"18:30-21:00"]])
        rows=cov.matrix(h,{d:dict(at=T-110,reason="confirmed_matching") for d in days},
                        {},{},{A:AREA,B:AREA})
        self.assertEqual(len(rows),21)
        for d in ("2026-12-26",HOLIDAY):
            self.assertEqual({r['slot'] for r in rows if r['day']==d},desktop.SLOTS)
        self.assertTrue(all(r["slot"]==NIGHT for r in rows if r["day"]=="2026-12-20"))
        self.assertEqual(sum(r["direct"] for r in rows),2)
        self.assertIn("11四祝",cov.build_report(h,rows,[],1,T)[1])

    def test_not_listed_compound_and_cached_are_not_zero(self):
        for reason,code in (("confirmed_empty","·"),("compound_empty","合"),("incomplete","?")):
            row=cov.matrix(health(),evidence(reason),{},probe(),{A:AREA})[0]
            self.assertEqual((row["state"],row["prior"],row["count"],cov.cell_code(row)),
                             ("待复核","NO_VACANCY",None,code))
            self.assertFalse(row["direct"])
        row=cov.matrix(health(),evidence(),probe(),{},{A:AREA})[0]
        self.assertEqual((row["state"],row["count"]),("明确无场",0))

    def test_malformed_stale_future_and_other_run_not_current(self):
        for data in (probe(at=T+1),probe(at=T-301),probe(at=T-9999),probe(count=False),
                     probe("AVAILABLE",0)):
            self.assertFalse(cov.matrix(health(),evidence(),data,{},{A:AREA})[0]["direct"])
        with self.assertRaises(ValueError):
            cov.matrix(health(days=2),evidence(),{},{})

    def test_source_disagreements_and_pending(self):
        cases=[(health(listed=[ROW]),probe()),(health(),probe("AVAILABLE",2)),
               (health(pending=[ROW]),probe("AVAILABLE",1))]
        for h,cells in cases:
            row=cov.matrix(h,evidence(),cells,{},{A:AREA})[0]
            self.assertEqual((row["state"],cov.cell_code(row)),("待复核","!"))
        self.assertEqual(cov.classify("not_listed","UNPUBLISHED"),"未开放")
        self.assertEqual(cov.classify("not_listed","UNAVAILABLE_MARK"),"待复核")
        self.assertEqual(cov.classify("outside_range",""),"范围外")

    def test_unresolved_slot_does_not_hide_other_slots_on_same_day(self):
        h=health(pending=[ROW])
        h["compound_dates"]=[DAY]
        rows=cov.matrix(h,evidence("pending_removal"),{},{},{A:AREA,B:AREA})
        a,b=sorted(rows,key=lambda row:row["venue"])
        self.assertEqual((cov.cell_code(a),cov.cell_code(b)),("!","合"))
        self.assertFalse(a["direct"] or b["direct"])
        summary,details,_=cov.build_report(h,rows,[],1,T)
        self.assertIn("消失待复核 1",summary)
        self.assertIn(f"|{AREA} {A}|待复核|消失待复核|未实测|",details)

    def test_zero_resolution_is_a_single_acknowledged_transition(self):
        h=health()
        h["slot_audit"]["desktop_zero_removals"]=[ROW]
        for sent in (True,False):
            h["slot_audit"]["report_sent"]=sent
            events=cov.timeline([(T-60,"1",{},SEEN),(T,"2",h,{} if sent else SEEN)],T)[0]
            removed=[e for e in events if e[3]=="不再显示"]
            self.assertEqual(len(removed),int(sent))
            if sent:
                self.assertIn("电脑版确认 0 面",removed[0][-1])

    def test_failure_limited_to_window_and_deferred_is_visible(self):
        h=health(days=2)
        h["deferred_dates"]=[HOLIDAY]
        result=cov.matrix(h,evidence("compound_empty"),
            {A:dict(state="QUERY_FAILED",at=T-25,start=DAY)}, {}, {A:AREA})
        self.assertEqual(result[0]["state"],"查询失败")
        self.assertTrue(all(r["mobile"]=="deferred" and not r["desktop"] for r in result[1:]))
        self.assertEqual(cov.classify("listed","QUERY_FAILED"),"有空场")

    def test_unmapped_mobile_listing_is_visible_without_granting_a_desktop_identity(self):
        unknown=[DAY,"港区","テスト競技場",NIGHT]
        known=[DAY,"港区","稲永SC第1競技場",NIGHT]
        h=health(listed=[unknown,known])
        rows=cov.matrix(h,evidence(),{unknown[2]:probe()[A]},{})
        unverified=next(r for r in rows if r["venue"]==unknown[2])
        self.assertEqual((unverified["state"],unverified["desktop"]),("有空场",""))
        summary,details,metrics=cov.build_report(h,rows,[],1,T)
        self.assertEqual(metrics["unmapped_venues"],1)
        self.assertIn(unknown[2],summary)
        unmapped=next(line for line in summary.splitlines() if "尚未匹配电脑版补查名单" in line)
        waiting=next(line for line in summary.splitlines() if "尚无明确面数" in line)
        self.assertNotIn(known[2],unmapped)
        self.assertIn(known[2],waiting)
        self.assertNotIn(unknown[2],waiting)
        self.assertEqual(metrics["listed_venues_without_measurement"],1)
        self.assertIn(known[2],details)
        self.assertNotIn(unknown[2],desktop.TARGETS)

    def test_conflicts_aged_resolved_and_removed_from_scope(self):
        conflict=[(DAY,NIGHT,A,"mobile_positive_desktop_zero")]
        queue=desktop.comparison_queue([],{DAY},NOW,conflict)
        self.assertEqual(queue,[dict(date=DAY,venue=A,time=NIGHT,at=T)])
        self.assertEqual(desktop.comparison_queue(queue,{DAY},NOW+timedelta(hours=1)),queue)
        self.assertFalse(desktop.comparison_queue(queue,{DAY},NOW,agreed=[(DAY,A,NIGHT)]))
        self.assertFalse(desktop.comparison_queue(queue,set(),NOW))
        self.assertFalse(desktop.comparison_queue(queue,{DAY},NOW+timedelta(hours=25)))
        self.assertFalse(desktop.comparison_queue([dict(queue[0],time="09:00-12:00")],{DAY},NOW))

    def test_exact_irregular_hours_held_to_identity_and_time_policy(self):
        name,slot="庄内緑地室内広場","09:00-12:30"
        ref = dict(sisetu="9901",syumoku="024",rimd=HOLIDAY.replace("-",""),kyocd="02")
        positive = dict(status="AVAILABLE",count=3,public_identities=[ref])
        raw = {(HOLIDAY,slot):positive,(HOLIDAY,"09:00-12:00"):dict(positive,public_identities=[]),
               (HOLIDAY,"12:30-12:30"):positive,(HOLIDAY,"25:00-26:00"):positive,
               (HOLIDAY,"12:30-14:70"):positive,(DAY,slot):positive}
        dates=desktop.summarize(raw,"9901",{HOLIDAY,DAY})
        self.assertEqual(dates,{HOLIDAY:{slot:dict(status="AVAILABLE",count=3)}})
        self.assertFalse(desktop.summarize(raw,"9902",{HOLIDAY}))
        self.assertFalse(desktop.monitored_slot(date.fromisoformat(DAY),slot))
        self.assertTrue(desktop.monitored_slot(date.fromisoformat(DAY),"17:30-21:00"))
        self.assertFalse(desktop.monitored_slot(date.fromisoformat(DAY),"18:00-20:59"))
        current = dict(at=T-30,venue=name,state="EVIDENCE",dates=dates)
        area=desktop.TARGETS[name]
        rows=cov.matrix(health(),{HOLIDAY:dict(at=T-90,reason="transport")},{name:current},{},{name:area})
        self.assertEqual([(r["slot"],r["count"]) for r in rows if r["direct"]],[(slot,3)])
        self.assertEqual(desktop.cache_stats({HOLIDAY},{name:current},NOW.date(),T)["slots"],1)
        self.assertEqual(desktop.comparison_queue([],{HOLIDAY},NOW,[(HOLIDAY,slot,name,"test")])[0]["time"],slot)
        self.assertFalse(desktop.comparison_queue([],{DAY},NOW,[(DAY,slot,name,"test")]))

    def test_live_windows_reject_noncurrent_malformed_out_of_scope_or_unknown(self):
        p=dict(probe("AVAILABLE",2)[A],venue=A)
        extra = dict(p,dates={},comparison_dates=p["dates"])
        self.assertEqual(desktop.live_calendars(extra,{DAY},T-300,T),[p])
        self.assertFalse(desktop.live_calendars(extra,{HOLIDAY},T-300,T))
        for invalid in (dict(p,at=None),dict(p,at=T+1),dict(p,at=T-301),dict(p,state="CACHE_ONLY"),
                        dict(p,venue="unknown"),dict(probe("AVAILABLE",True)[A],venue=A)):
            self.assertFalse(desktop.live_calendars(invalid,{DAY},T-300,T))

    def test_slot_rates_deduplicate_history_and_never_inflate_current(self):
        h=health(days=2,listed=[ROW])
        h["comparison_queue"]=[dict(venue=A,date=DAY,time=NIGHT,at=T-1800)]
        history=probe("AVAILABLE",3,T-500)
        zero=dict(status="NO_VACANCY",count=0)
        history[A]["calendar"]={HOLIDAY:{
            "09:00-12:00":dict(zero,at=T-86400),"12:00-15:00":dict(zero,at=T-86399),
            "15:00-18:00":dict(zero,at=T-600),NIGHT:dict(zero,at=T+1)}}
        live=probe()
        live[A]["dates"][HOLIDAY]={"15:00-18:00":dict(status="UNAVAILABLE_MARK",count=None)}
        ev={**evidence(),HOLIDAY:dict(at=T-100,reason="confirmed_empty")}
        rows=cov.matrix(h,ev,live,history,{A:AREA,B:AREA})
        rates=cov.venue_coverage(rows,h)
        v=rates[AREA,A]
        self.assertEqual((v["current"],v["recent"],v["slots"],v["last"]),(1,2,5,T-30))
        self.assertEqual((v["queued"],v["overdue"],rates[AREA,B]["recent"]),(1,1,0))
        summary,details,stats=cov.build_report(h,rows,[],1,T)
        self.assertIn("1/10",summary)
        self.assertIn("2 (40.0%)",details)
        self.assertIn("30 分钟 · 优先",details)
        self.assertEqual(stats["desktop_venues_24h"],1)
        failure={A:dict(state="QUERY_FAILED",start=DAY,at=T-25)}
        rows=cov.matrix(h,ev,failure,history,{A:AREA})
        self.assertEqual(cov.venue_coverage(rows,h)[AREA,A]["current"],0)
        self.assertTrue(all(r["count"] is None for r in rows))

    def test_priority_at_horizon_uses_full_offered_window_and_obeys_cooldown(self):
        end=date.fromisoformat("2027-02-28")
        allowed={(end-timedelta(days=i)).isoformat() for i in range(20)}
        target=end.isoformat()
        ranks={(A,target):-30,(B,target):0}
        def plan(state):
            return desktop.plan({target},{},state,NOW.date(),T,allowed_days=allowed,priority=ranks)
        self.assertEqual(plan({}),(A,end-timedelta(days=13),{target}))
        self.assertEqual(plan({A:dict(at=T-1799)})[0],B)
        allowed.clear()
        allowed.add(target)
        self.assertEqual(plan({}),(A,end,{target}))

    def test_listed_venue_without_a_count_precedes_rotation_but_not_a_disagreement(self):
        name = "天白SC第2競技場"
        previous = {"observed":dict(area="天白区",venue=name,date=DAY,time=NIGHT)}
        old = dict(at=T-3600,dates={DAY:{NIGHT:dict(status="UNPUBLISHED",count=None)}})
        def select(state,priority=None):
            return desktop.plan({DAY},previous,state,NOW.date(),T,priority=priority,rotate=True)[0]
        self.assertEqual(select({name:old}),name)
        self.assertEqual(select({name:old},{(B,DAY):-31}),B)
        self.assertEqual(select({name:old},{("東SC第1競技場",DAY):1}),"東SC第1競技場")
        self.assertNotEqual(select({name:dict(old,at=T-1600)}),name)
        measured=dict(at=T-86399,dates={DAY:{NIGHT:dict(status="NO_VACANCY",count=0)}})
        self.assertNotEqual(select({name:measured}),name)
        self.assertEqual(select({name:dict(measured,at=T-86400)}),name)
        previous["observed"]["area"]="中区"
        self.assertNotEqual(select({name:old}),name)

    def test_unmeasured_focus_listing_beats_rotation_with_unrelated_day_already_measured(self):
        venue = "東SC第1競技場"
        previous={"live":dict(area="東区",venue=venue,date=DAY,time=NIGHT)}
        state={venue:dict(at=T-4000,dates={"2026-12-24":{NIGHT:dict(status="NO_VACANCY",count=0)}})}
        days={DAY,"2026-12-24"}
        plan=desktop.plan(days,previous,state,NOW.date(),T,rotate=True)
        self.assertEqual(plan[0],venue)
        self.assertIn(DAY,plan[2])

    def test_zero_coverage_window_must_include_matching_listing(self):
        name = "中SC第2競技場"
        last=date(2027,2,28)
        allowed={(last-timedelta(days=i)).isoformat() for i in range(40)}
        previous={"row":dict(area="中区",venue=name,date=last.isoformat(),time=NIGHT)}
        venue,start,window=desktop.plan(allowed,previous,{},NOW.date(),T,rotate=True,allowed_days=allowed)
        self.assertEqual(venue,name)
        self.assertIn(last.isoformat(),window)
        self.assertLess((last-start).days,14)
        previous["row"]["date"]="2026-12-20"
        previous["row"]["time"]="09:00-12:00"
        today=NOW.date().isoformat()
        self.assertNotEqual(desktop.plan({today},previous,{},NOW.date(),T,rotate=True)[0],name)

    def test_recovered_desktop_tip_and_mobile_errors_reported_once(self):
        h=health(listed=[ROW])
        h.update(desktop_mobile_rechecks={DAY:"checked"},mobile_503=2,mobile_timeouts=1)
        h["slot_audit"]["desktop_recovered"]=[ROW]
        events,_,_=cov.timeline([(T,"1",h,SEEN),(T,"1",h,SEEN)],T)
        self.assertEqual([e[3] for e in events],["电脑提示后手机补查找回"])
        rows=cov.matrix(h,evidence(),probe("AVAILABLE",2),{},{A:AREA})
        summary,_,m=cov.build_report(h,rows,events,1,T)
        self.assertIn("503 共 2 次，超时 1 次",summary)
        self.assertIn("电脑提示后手机补查找回 1 条",summary)
        self.assertEqual((m["unmeasured_listings"],m["desktop_recovered"]),(0,1))

    def test_queue_only_recovery_labels_current_listing_and_historical_count_separately(self):
        h=health(listed=[ROW])
        item=dict(date=DAY,venue=A,time=NIGHT)
        h.update(queued_mobile_rechecks={DAY:"checked"},mobile_recheck_scopes={DAY:"night"},
                 mobile_pacing_seconds=11.5,comparison_queue=[dict(item,at=T-3600)],
                 comparison_history=[dict(item,last=T-1800,checks=1,count=2)])
        h["slot_audit"]["queued_recovered"]=[ROW]
        events,_,_=cov.timeline([(T,"1",h,SEEN)],T)
        self.assertEqual([e[3] for e in events],["差异队列手机补查找回"])
        rows=cov.matrix(h,evidence(),{},{},{A:AREA})
        summary,details,_=cov.build_report(h,rows,events,1,T)
        self.assertIn("夜间补查 1 天，手机找回 1 条",summary)
        self.assertIn("等待 11.5 秒",summary)
        self.assertIn("本轮手机已列出",details)
        self.assertIn("上次电脑实测 12/20 19:01 2 面（仅供复核）",details)
        self.assertNotIn("手机未列出",details)

    def test_rotating_probe_yields_to_conflicts_and_respects_cooldown(self):
        other="東SC第1競技場"
        def choice(state,priority=None):
            return desktop.plan([DAY],{},state,NOW.date(),T,priority=priority,rotate=True)[0]
        self.assertIn(choice({}),desktop.SHOWA)
        self.assertEqual(choice({A:dict(at=T-60)}),B)
        self.assertEqual(choice({},{(other,DAY):0}),other)
        self.assertNotEqual(choice({other:dict(at=T-60)},{(other,DAY):0}),other)


class ShowaTests(unittest.TestCase):
    def setUp(self):
        # Synthetic values for offline matching only.
        self.row=[DAY,A,"9901","95",NIGHT,A,AREA]
        self.mobile=[dict(source="sps04002",observed="2026-12-20",row=self.row)]
        self.links=[["9901",DAY,NIGHT,"95"]]
        self.key=A+"|"+NIGHT

    def audit(self,coverage=None):
        gaps=exact.public_gaps(NOW,self.mobile,self.links)
        return exact.showa_audit(NOW,self.mobile,self.links,coverage or {},gaps)[A]

    def test_no_invented_fetch_time_or_same_court_day(self):
        self.links[0][1]="2026-12-24"
        a=self.audit()
        self.assertEqual(a["state"],"MATCH")
        self.assertEqual(a["same_court_dates"],[])
        self.assertIsNone(a["last_desktop_probe"])
        self.assertEqual(a["review_due"],["desktop"])
        self.assertEqual(self.audit({"_slot_last_probe":{self.key:{"desktop":"2026-12-19"}}})["review_due"],[])

    def test_conflicting_missing_expired_or_wrong_area_link_not_promoted(self):
        self.links.append(["9901",DAY,NIGHT,"96"])
        self.assertEqual(self.audit()["state"],"CONFLICT")
        self.assertIsNone(self.audit()["pair"])
        self.links.pop()
        self.mobile[0]["observed"]="2026-12-13"
        self.assertEqual(self.audit()["state"],"GAP")
        self.mobile[0]["observed"]="2026-12-20"
        self.row[-1]="東区"
        self.assertEqual(self.audit()["state"],"GAP")

    def test_day_six_renewal_requires_current_row_and_no_same_day_attempt(self):
        coverage={"_slot_last_probe":{self.key:{"desktop":"2026-12-14"}}}
        def target(rows):
            return exact.select_night_gap(NOW,rows,self.mobile,self.links,coverage)
        self.assertFalse(target([]))
        self.assertEqual(target([self.row]),(DAY,A))
        coverage["_slot_last_probe"][self.key]["desktop"]="2026-12-15"
        self.assertFalse(target([self.row]))
        coverage["_slot_last_probe"].clear()
        coverage["_slot_desktop_attempt"]={self.key:dict(date="2026-12-20",epoch=T-7200)}
        self.assertFalse(target([self.row]))


class HistoryTests(unittest.TestCase):
    def test_desktop_counts_last_day_and_deduplicates_run(self):
        stats=cov.Counter()
        service=dict(probes=1,calendars=1,retries=1,recovered=1,entry_503=1,entry_timeouts=0,paused=0)
        sample=dict(desktop_service=service,desktop_early_attempt=True)
        history=[(T-86400,"a",sample,{}),(T-86399,"b",sample,{}),(T-86000,"b",sample,{}),
                 (T-100,"c",{},{}),(T,"d",dict(desktop_service={"paused":1}),{})]
        events,runs,first=cov.timeline(history,T,stats)
        self.assertEqual((stats["calendars"],stats["probes"],stats["paused"]),(1,1,1))
        report,_,metrics=cov.build_report(health(),[],events,runs,first,stats)
        self.assertIn("重试 1 次，其中 1 次拿到有效日历",report)
        self.assertIn("提前补查 1/1 次",report)
        self.assertEqual(metrics["desktop_24h"]["entry_503"],1)

    def test_cutoff_baseline_short_reappearance_expiry_and_deduplication(self):
        before=T-cov.WEEK
        expired={"past":dict(date="2026-12-12",area=AREA,venue=A,time=NIGHT)}
        snapshots=[(before-400,"1",{},dict(SEEN,**expired)),(before-100,"2",{},{}),
                   (before+100,"3",{},SEEN),(T-60,"4",{"run_id":"5"},{}),
                   (T,"5",{"run_id":"5"},SEEN),(T+1,"6",{},SEEN)]
        events,runs,first=cov.timeline(snapshots,T)
        self.assertEqual((runs,first),(2,before+100))
        self.assertEqual([e[3] for e in events],["不再显示","30 分钟内再现"])

    def test_pending_history_failure_and_recovered_are_distinct(self):
        h=health(listed=[ROW])
        h["slot_audit"].update(recovered=[ROW],pair_recovered=[ROW],report_sent=False)
        h["desktop_conflicts"]=[[DAY,NIGHT,A,"mobile_positive_desktop_zero"]]
        history=[(T-600,"1",{},SEEN),(T,"2",h,SEEN)]
        events=cov.timeline(history,T)[0]
        self.assertEqual({e[3] for e in events},
                         {"手机有空，电脑为零","消失复查找回","双日缺项补查找回","汇总未确认送达"})
        self.assertTrue(all(list(e[4:8])==ROW for e in events))

    def test_offline_git_history_and_exports(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.dict(os.environ,
                {"GITHUB_RUN_ID":"999","GITHUB_RUN_ATTEMPT":"1","GITHUB_STEP_SUMMARY":"summary.md"}):
            cov.git("init","-q")
            for i,seen in enumerate(({},SEEN)):
                Path("seen.json").write_text(json.dumps(seen))
                cov.git("add","seen.json")
                moment=f"@{T-1000+500*i} +0900"
                with patch.dict(os.environ,{"GIT_AUTHOR_DATE":moment,"GIT_COMMITTER_DATE":moment}):
                    cov.git("-c","user.name=Test","-c","user.email=test@localhost","commit","-qm","scan")
            h=dict(health(listed=[ROW]),run_id="999",run_attempt="1")
            Path("monitor_channel_health_run.json").write_text(json.dumps(h))
            Path("monitor_date_evidence_run.json").write_text(json.dumps(evidence()))
            cov.main()
            self.assertIn("3 份快照",Path("summary.md").read_text())
            report=Path("coverage/monitor_coverage.md").read_text()
            self.assertTrue(report.startswith(f"<!-- scan {T} -->\n"))
            self.assertIn("新增 1",report)
            with open("coverage/slots.csv",encoding="utf-8-sig") as f:
                self.assertEqual(len(list(csv.reader(f))),1+len(desktop.TARGETS))
            with open("coverage/venues.csv",encoding="utf-8-sig") as f:
                venues = list(csv.DictReader(f))
                self.assertEqual(len(venues),len(desktop.TARGETS))
                for v in venues:
                    closed = v["场馆"]=="緑SC第1競技場"
                    self.assertEqual(v["近24小时电脑实测率"],"休馆" if closed else "0.0%")
                    self.assertEqual(v["目标时段"],"0" if closed else "1")
            self.assertIn(A,Path("coverage/changes.csv").read_text())
            with patch.dict(os.environ,{"GITHUB_RUN_ATTEMPT":"2"}), self.assertRaises(ValueError):
                cov.main()

    def test_no_partial_key_or_formula_execution(self):
        self.assertFalse(list(cov.coordinates([["bad",AREA,A,NIGHT],[DAY,AREA,A,"24:10-25:00"]])))
        self.assertEqual(cov.safe(" =1+2"),"' =1+2")


if __name__=="__main__":
    unittest.main()
