"""Public data only. No live browser, network, Discord or account access."""
import csv
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir
from datetime import datetime, timedelta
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
        self.assertNotIn(known[2],summary)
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
        sample=dict(desktop_service=service)
        history=[(T-86400,"a",sample,{}),(T-86399,"b",sample,{}),(T-86000,"b",sample,{}),
                 (T-100,"c",{},{}),(T,"d",dict(desktop_service={"paused":1}),{})]
        events,runs,first=cov.timeline(history,T,stats)
        self.assertEqual((stats["calendars"],stats["probes"],stats["paused"]),(1,1,1))
        report,_,metrics=cov.build_report(health(),[],events,runs,first,stats)
        self.assertIn("重试 1 次，其中 1 次拿到有效日历",report)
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
            self.assertIn(A,Path("coverage/changes.csv").read_text())
            with patch.dict(os.environ,{"GITHUB_RUN_ATTEMPT":"2"}), self.assertRaises(ValueError):
                cov.main()

    def test_no_partial_key_or_formula_execution(self):
        self.assertFalse(list(cov.coordinates([["bad",AREA,A,NIGHT],[DAY,AREA,A,"24:10-25:00"]])))
        self.assertEqual(cov.safe(" =1+2"),"' =1+2")


if __name__=="__main__":
    unittest.main()
