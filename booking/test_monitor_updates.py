"""Offline tests for live Discord updates, rechecks and desktop rotation."""
import contextlib
import json
import os
import shutil
import time
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor
import monitor_delivery as delivery
import monitor_desktop as desktop
from site_calendar import JST

WEBHOOK = "https://discord.com/api/webhooks/100/test-only?thread_id=777&wait=false"
DAY = "2026-12-23"
ROW = dict(date=DAY, area="熱田区", venue="市体育館競技場", time="18:00-21:00")
KEY = "|".join(ROW.values())
EMPTY = "<p>該当する施設はありません</p>"
COMPOUND = "<p>空き施設がないか、空き照会可能期間外です。</p>"
SLOT = ("<p>No.</p><p>施設</p><p>市体育館競技場</p><p>地域</p><p>熱田区</p>"
        "<p>月日</p><p>12月23日</p><p>供用区分</p><p>18:00-21:00</p>")


def receipt(mid="123456789"):
    r = MagicMock()
    r.__enter__.return_value = r
    r.status = 200
    r.read.return_value = json.dumps({"id":mid}).encode()
    return r


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026,12,20,9,51,44,tzinfo=JST).astimezone(tz)


class Offline(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(contextlib.chdir(directory))
        stack.enter_context(patch.dict(os.environ, {"DISCORD_WEBHOOK_URL":WEBHOOK,
            "DISCORD_USER_ID":"123", "BOOKING_MODE":"OFF", "BOOKING_SUBMIT":"NO",
            "PUBLIC_DESKTOP_MONITOR":"NO", "PUBLIC_VACANCY_EXPORT":"NO",
            "BOOKING_SHARED_TEST":"NO", "GITHUB_STEP_SUMMARY":"", "MONITOR_PAIR_QUERY":"YES"}))
        stack.enter_context(patch("socket.socket",side_effect=AssertionError("network forbidden")))
        stack.enter_context(patch.object(monitor.dt,"datetime",Clock))
        stack.enter_context(patch.object(monitor.time,"sleep"))
        self.browser = stack.enter_context(patch.object(monitor,"BrowserSession",
                                            side_effect=AssertionError("no live browser")))
        self.open = stack.enter_context(patch.object(delivery.urllib.request,"urlopen",return_value=receipt()))

    def scan(self, response, *, days=(23,), old=None, pair=False, snapshot=False):
        if old is not None:
            Path("seen.json").write_text(json.dumps(old))
        calls = []
        def fetch(opener, path, fields=None):
            if path == monitor.browser_fallback.HOME:
                return "<html></html>"
            if path == "sps04001":
                radio = ('<input type="radio" name="joken" value="1">'
                         '<input type="radio" name="joken" value="2">') if pair else ""
                return ('<form name="user"><input name="syumoku" value="024">' + radio +
                        '</form><select name="month"><option value="12">12</option></select>')
            self.assertEqual(path, "sps04002")
            calls.append((fields["day"],fields["kyoyo1"],fields["joken"]))
            return "<p>空き検索結果</p>" + response(calls)
        with patch.object(monitor,"coverage_plan",return_value=[date(2026,12,i) for i in days]), \
             patch.object(monitor,"fetch",side_effect=fetch):
            monitor.main(snapshot_only=snapshot)
        return calls

    def test_year_end_notice_requires_receipt_and_survives_fresh_checkout(self):
        import monitor_recovery as recovery
        import save_monitor_state as state
        class Closed(Clock):
            @classmethod
            def now(cls,tz=None):
                return cls(2026,12,29,8,5,tzinfo=JST)
        with patch.object(monitor.dt,"datetime",Closed),patch.object(monitor,"send_discord") as send:
            monitor.main(snapshot_only=True)
            send.assert_not_called()
            send.return_value=False
            with self.assertRaises(RuntimeError):
                monitor.main()
            self.assertFalse(recovery.PENDING_NOTICE.exists())
            send.return_value=True
            monitor.main()
            state.git("init","--bare","--initial-branch=main","remote")
            state.git("init","--initial-branch=main",".")
            state.git("remote","add","origin",str(Path("remote").resolve()))
            recovery.NOTICE.write_text("{}")
            state.git("add",str(recovery.NOTICE))
            state.git("-c","user.name=Test","-c","user.email=test@localhost","commit","-qm","initial")
            state.git("push","origin","main")
            Path("seen.json").write_text("unpublished")
            state.save_notice()
            state.save_notice()
            self.assertEqual(state.git("rev-list","--count","origin/main").stdout.strip(),"2")
            self.assertEqual(Path("seen.json").read_text(),"unpublished")
            state.git("restore","--source=origin/main","--",str(recovery.NOTICE))
            monitor.main()
            self.assertEqual(send.call_count,2)
            self.assertFalse(recovery.notice_due(datetime(2027,1,3,23,tzinfo=JST)))
            reopen=datetime(2027,1,4,8,tzinfo=JST)
            self.assertTrue(recovery.notice_due(reopen))
            recovery.acknowledge_notice(reopen)
            recovery.PENDING_NOTICE.replace(recovery.NOTICE)
            self.assertFalse(recovery.notice_due(reopen))

    def test_repeated_gaps_precede_aging_and_regular_dates(self):
        import monitor_recovery as recovery
        t=int(Clock.now(JST).timestamp())
        d="2026-12-25"
        health=dict(gap_streaks={d:2},retry_dates=[d])
        self.assertEqual(recovery.streaks(health,[d,DAY]),{d:3,DAY:1})
        self.assertEqual(recovery.streaks(health,[]),{})
        Path("monitor_channel_health.json").write_text(json.dumps(health))
        Path("monitor_date_success.json").write_text(json.dumps({"2026-12-24":t-1350,DAY:t-86400}))
        with patch.object(monitor.time,"time",return_value=t):
            calls=self.scan(lambda _:EMPTY,days=(23,24,25))
        self.assertEqual([int(day) for day,_,_ in calls[:3]],[25,24,23])

    def test_discrepancy_only_counts_distinct_live_observations(self):
        import monitor_recovery as recovery
        now=Clock.now(JST)
        t=int(now.timestamp())
        day,venue,slot="2027-01-05","志段味SL競技場","18:00-21:00"
        queue=[dict(date=day,venue=venue,time=slot,at=t-1200)]
        conflicts=[(day,slot,venue,2)]
        history=[]
        cell=dict(status="AVAILABLE",count=2)
        for stamp in [t-1200,t-600,t-600,t]:
            live=dict(at=stamp,venue=venue,dates={day:{slot:cell}})
            history=recovery.comparison_history(history,queue,conflicts,[live],now)
        self.assertEqual(history[0]["checks"],3)
        label=recovery.comparison_label(queue[0],history,now)
        self.assertIn("3 次",label)
        self.assertIn("2 面（仅供复核）",label)
        self.assertEqual(recovery.comparison_history(history,[],[],[],now),[])
        self.assertEqual(recovery.comparison_history(history,queue,[],[],datetime(2026,12,22,tzinfo=JST)),[])
        cell.update(status="NO_VACANCY",count=0)
        self.assertFalse(recovery.comparison_history(history,queue,[],[live],now))

    def test_closures_leave_mobile_dates_and_other_venues_open(self):
        from site_calendar import venue_closed
        midori="緑SC第1競技場"
        chikusa="千種SC第1競技場"
        naka="中SC第2競技場"
        start=date(2027,1,4)
        self.assertTrue(venue_closed(midori,date(2027,3,31)))
        self.assertFalse(venue_closed(midori,date(2027,4,1)))
        self.assertTrue(venue_closed(chikusa,date(2027,2,28)))
        self.assertFalse(venue_closed(chikusa,date(2027,3,1)))
        self.assertTrue(venue_closed(naka,date(2027,2,5)))
        self.assertFalse(venue_closed(naka,date(2027,2,11)))
        self.assertIn("稲永SC第2競技場",desktop.TARGETS)
        with patch.dict(desktop.TARGETS,{midori:"緑区",chikusa:"千種区"},clear=True):
            self.assertIsNone(desktop.plan([start.isoformat()],{},{},start,1800000000))
        with patch.dict(desktop.TARGETS,{naka:"中区"},clear=True):
            days=["2027-02-05","2027-02-06"]
            self.assertEqual(desktop.plan(days,{},{},start,1800000000),
                             (naka,date(2027,2,6),{"2027-02-06"}))

    def test_local_report_receipt_is_not_in_public_files(self):
        from booking_report import Decisions
        with patch.dict(os.environ,BOOKING_SHARED_TEST="YES",GITHUB_RUN_ID="77",GITHUB_RUN_ATTEMPT="1"):
            self.scan(lambda _:SLOT)
        snapshot=json.loads(Path("booking_shared_run.json").read_text())
        self.assertEqual(snapshot["discord_report"]["id"],"123456789")
        self.assertNotIn(WEBHOOK,str(snapshot))
        self.assertNotIn("123456789",Path("monitor_channel_health_run.json").read_text())
        summary=Decisions()
        summary.candidates=1
        summary.skip("OCCUPIED",ROW)
        self.assertTrue(summary.attach(snapshot,delivery.send_discord))
        post,monthly,decision=[c.args[0] for c in self.open.call_args_list]
        self.assertEqual([x.method for x in (post,monthly,decision)],["POST","PATCH","PATCH"])
        self.assertEqual(monthly.full_url,decision.full_url)
        edited=json.loads(decision.data)
        self.assertTrue(edited["content"].startswith(json.loads(monthly.data)["content"]))
        self.assertIn("已有预约",edited["content"])
        self.assertEqual(set(edited),{"content","allowed_mentions"})

    def test_disagreement_uses_night_after_all_day_but_never_narrows_weekend(self):
        t=int(Clock.now(JST).timestamp())
        name="志段味SL競技場"
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        for num,scope in [(23,"05"),(26,"07")]:
            day=f"2026-12-{num}"
            prior=dict(timestamp=t-900,comparison_queue=[dict(date=day,venue=name,time=ROW["time"],at=t-3200)])
            Path("monitor_channel_health.json").write_text(json.dumps(prior))
            cells={day:{ROW["time"]:dict(status="AVAILABLE",count=2)}}
            item=dict(venue=name,at=t,state="EVIDENCE",dates=cells)
            listing=SLOT.replace(ROW["venue"],name).replace(ROW["area"],"守山区").replace("23日",f"{num}日")
            with patch.object(desktop,"run",return_value={**item,"probes":[item]}), \
                 patch.object(monitor.time,"time",return_value=t):
                calls=self.scan(lambda c:listing if len(c)==3 else EMPTY,days=(num,27),old={})
            self.assertEqual(calls,[(str(num),"07","1"),("27","07","1"),(str(num),scope,"1")])
            h=json.loads(Path("monitor_channel_health_run.json").read_text())
            self.assertEqual(h["comparison_queue"],[])
            self.assertEqual(h["mobile_recheck_scopes"][day],"night" if scope=="05" else "all_day")
            self.assertEqual(h["slot_audit"]["desktop_recovered"],[[day,"守山区",name,ROW["time"]]])

    def test_extra_rotation_retains_first_window_and_skips_duplicate_venue(self):
        t=int(Clock.now(JST).timestamp())
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        Path("monitor_channel_health.json").write_text(json.dumps(dict(timestamp=t-900,scan_status="HEALTHY")))
        choices=[]
        def lookup(name,start,deadline,*,diagnostic):
            choices.append(name)
            diagnostic.update(http=200,entry_attempts=[{"http":200}])
            return "9901",{(d,ROW["time"]):dict(status="NO_VACANCY",count=0)
                           for d in [DAY,"2026-12-24"]}
        with patch.object(monitor.time,"time",return_value=t),patch.object(desktop,"query_calendar",side_effect=lookup):
            self.scan(lambda c:COMPOUND,days=(23,24))
        saved=json.loads(desktop.RUN_STATE.read_text())
        self.assertEqual(len(set(choices)),2)
        self.assertEqual(set(saved),set(choices))
        self.assertEqual(set(saved[choices[0]]["dates"]),{DAY,"2026-12-24"})
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertTrue(h["desktop_extra_window"])
        self.assertEqual(h["desktop_service"]["calendars"],2)

    def test_no_extension_on_failure_timeout_retry_pause_or_old_window(self):
        t=int(Clock.now(JST).timestamp())
        good=dict(stage="complete",elapsed_ms=3500,http=200,entry_attempts=[dict(http=200)])
        def can(trace,stamp=t,state="EVIDENCE"):
            return desktop.can_extend(dict(probes=[dict(at=stamp,state=state,diagnostic=trace)]),t,t)
        self.assertTrue(can(good))
        self.assertFalse(can(good,t-1))
        self.assertFalse(can(good,state="QUERY_FAILED"))
        for delta in (dict(elapsed_ms=10000),dict(http=503),dict(pause_until=t+30),
                      dict(entry_attempts=[dict(http=503),dict(http=200)])):
            self.assertFalse(can({**good,**delta}))

    def test_queued_missing_evening_during_cooldown_only_schedules_mobile(self):
        os.environ.update(PUBLIC_DESKTOP_MONITOR="YES",BOOKING_SHARED_TEST="YES")
        t=int(Clock.now(JST).timestamp())
        name="志段味SL競技場"
        queued=dict(date=DAY,time=ROW["time"],venue=name,at=t-3600)
        prior=dict(timestamp=t-900,comparison_queue=[queued])
        Path("monitor_channel_health.json").write_text(json.dumps(prior))
        with patch.object(monitor.time,"time",return_value=t),patch.object(desktop,"run",return_value=None):
            calls=self.scan(lambda _:EMPTY,days=(23,24))
        self.assertEqual(calls,[("23","07","1"),("24","05","1"),("23","05","1")])
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(h["queued_mobile_rechecks"],{DAY:"checked"})
        self.assertEqual(h["comparison_queue"],[queued])
        self.assertFalse(h["slot_audit"]["listed"])
        self.assertFalse(json.loads(Path("booking_shared_run.json").read_text())["slots"])

    def test_night_only_listing_survives_next_all_day_omission_without_duplicate(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        name="志段味SL競技場"
        identity=dict(date=DAY,time=ROW["time"],venue=name)
        queued=dict(identity,at=t-3600)
        prior=dict(timestamp=t-900,comparison_queue=[queued],
                   comparison_history=[dict(identity,count=2,last=t-900,checks=1)])
        listing=SLOT.replace(ROW["venue"],name).replace(ROW["area"],"守山区")
        expected=[[DAY,"守山区",name,ROW["time"]]]
        for i in range(2):
            Path("monitor_channel_health.json").write_text(json.dumps(prior))
            with patch.object(monitor.time,"time",return_value=t),patch.object(desktop,"run",return_value=None):
                calls=self.scan(lambda c:listing if c[-1][:2]==("23","05") else EMPTY,days=(23,24))
            self.assertEqual([c[1] for c in calls if c[0]=="23"],["07","05"])
            prior=json.loads(Path("monitor_channel_health_run.json").read_text())
            audit=prior["slot_audit"]
            self.assertEqual(audit["listed"],expected)
            self.assertEqual(audit["queued_recovered"],expected if i==0 else [])
            self.assertEqual(audit["recovered"],[] if i==0 else expected)
            self.assertEqual(audit["new"],expected if i==0 else [])
            self.assertFalse(audit["removed"] or audit["pending"])
            self.assertEqual(prior["comparison_queue"],[queued])
            message=str(json.loads(self.open.call_args.args[0].data))
            self.assertIn("本轮手机已列出",message)
            self.assertIn("上次电脑实测 12/20 09:36 2 面（仅供复核）",message)
            self.assertNotIn("手机未列出",message)

    def test_mobile_pacing_counts_elapsed_time_and_preserves_budget(self):
        pacer=monitor.MobilePacer()
        clock=[0.]
        def advance(delay):
            clock[0]+=delay
        with patch.object(monitor.time,"monotonic",side_effect=lambda:clock[0]), \
             patch.object(monitor.time,"sleep",side_effect=advance) as sleep:
            for _ in range(5):
                self.assertTrue(pacer.ready(100,25))
            sleep.assert_not_called()
            advance(1)
            self.assertFalse(pacer.ready(28,25))
            sleep.assert_not_called()
            self.assertTrue(pacer.ready(100,25))
            sleep.assert_called_once_with(2)
            advance(30)
            self.assertTrue(pacer.ready(100,25))
            self.assertEqual(sleep.call_count,1)
            self.assertEqual((pacer.waited,pacer.starts),(2,7))

    def test_second_desktop_failure_keeps_first_success_and_its_complete_calendar(self):
        t=int(Clock.now(JST).timestamp())
        days={DAY,"2026-12-24"}
        venue=desktop.SHOWA[0]
        targets=[]
        def query(name,start,deadline,*,diagnostic):
            targets.append(name)
            diagnostic.update(http=200,entry_attempts=[{"http":200}])
            if name!=venue:
                raise TimeoutError("do not publish raw errors")
            return "9901",{(d,ROW["time"]):dict(status="NO_VACANCY",count=0) for d in days}
        with patch.object(monitor.time,"time",return_value=t),patch.object(desktop,"query_calendar",side_effect=query):
            first=desktop.run({DAY},{},Clock.now(JST).date(),time.monotonic()+70,
                              priority={(venue,DAY):0},allowed_days=days,max_probes=1)
            second=desktop.run(days,{},Clock.now(JST).date(),time.monotonic()+70,resume=first)
        self.assertEqual(len(targets),2)
        self.assertNotEqual(targets[0],targets[1])
        self.assertEqual(second["state"],"EVIDENCE")
        self.assertEqual([p["state"] for p in second["probes"]],["EVIDENCE","QUERY_FAILED"])
        saved=json.loads(desktop.RUN_STATE.read_text())
        self.assertEqual(set(saved[venue]["dates"]),days)
        self.assertEqual(set(saved),set(targets))
        self.assertEqual(len(desktop.live_calendars(second,days,t,t)),1)

    def test_scan_status_and_start_to_start_interval(self):
        self.assertEqual(monitor.scan_status(64,64),"HEALTHY")
        self.assertEqual(monitor.scan_status(64,64,1),"PARTIAL")
        self.assertEqual(monitor.scan_status(54,64),"PARTIAL")
        self.assertEqual(monitor.scan_status(0,64),"CRITICAL")
        self.assertEqual(monitor.scan_status(31,64),"CRITICAL")
        self.assertEqual(monitor.scan_status(64,64,delivered=False),"CRITICAL")
        now=Clock.now(JST)
        t=int(now.timestamp())
        for bad in (t+1, t-86400, "yesterday", True, t-40):
            self.assertIsNone(monitor.scan_interval(dict(started_at=bad,timestamp=t-120),now))
        Path("monitor_channel_health.json").write_text(json.dumps({"started_at":t-3311,"timestamp":t-3250}))
        self.scan(lambda _: EMPTY)
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(h["scan_interval_seconds"],3311)
        report=json.loads(self.open.call_args.args[0].data)
        self.assertIn("55分11秒",report["content"])
        self.assertIn("启动间隔 55分11秒",report["embeds"][0]["footer"]["text"])

    def test_repeated_503s_cannot_spend_wait_budget_twice(self):
        clock=[100.]
        self.browser.side_effect=None
        self.browser.return_value.query.side_effect=monitor.browser_fallback.PublicPageError(
            "search", MagicMock(status=503,headers={}))
        def failure(calls):
            if calls[-1][0]=="23":
                return EMPTY
            raise HTTPError("offline",503,"busy",{},None)
        with patch.object(monitor.time,"monotonic",side_effect=lambda:clock[0]), \
             patch.object(monitor.time,"sleep",side_effect=lambda delay:clock.__setitem__(0,clock[0]+delay)):
            with self.assertRaisesRegex(RuntimeError,"Incomplete full-range"):
                self.scan(failure,days=(23,24,25,26,27,28),old={KEY:ROW})
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(h["scan_status"],"CRITICAL")
        self.assertGreater(h["mobile_503"],2)
        self.assertGreater(h["recovery_wait_seconds"],0)
        self.assertLessEqual(h["recovery_wait_seconds"],180)
        self.assertLess(clock[0]-100,185)
        self.assertEqual(h["recovery_stop"],"cooldown_limit")
        self.assertEqual(h["retry_dates"],[f"2026-12-{i}" for i in range(24,29)])
        self.assertTrue(h["deferred_dates"])
        self.assertIn(KEY,json.loads(Path("seen.json").read_text()))
        self.assertTrue(h["slot_audit"]["report_sent"])
        self.assertIn("严重异常",json.loads(self.open.call_args.args[0].data)["content"])

    def test_busy_mobile_form_does_not_trigger_an_immediate_homepage_request(self):
        session=monitor.browser_fallback.BrowserSession.__new__(monitor.browser_fallback.BrowserSession)
        for status in (502,503,504):
            page=MagicMock()
            page.goto.return_value=MagicMock(status=status,headers={})
            with self.assertRaises(monitor.browser_fallback.PublicPageError) as raised:
                session.search_page(page,lambda ms:ms)
            self.assertEqual(raised.exception.code,status)
            page.goto.assert_called_once()
            self.assertEqual(page.goto.call_args.args[0],monitor.browser_fallback.SEARCH)

    def test_unhinted_busy_response_recovers_same_day_after_shared_pause(self):
        clock=[100.0]
        self.browser.side_effect=None
        def recover(day,fields,deadline):
            self.assertEqual(day.isoformat(),DAY)
            self.assertGreaterEqual(clock[0],100+monitor.BUSY_SWITCH_SECONDS)
            self.assertLessEqual(deadline-clock[0],25)
            return "<p>空き検索結果</p>"+SLOT
        self.browser.return_value.query.side_effect=recover
        def busy(calls):
            raise HTTPError("offline",503,"busy",{},None)
        with patch.object(monitor.time,"monotonic",side_effect=lambda:clock[0]), \
             patch.object(monitor.time,"sleep",side_effect=lambda delay:clock.__setitem__(0,clock[0]+delay)):
            calls=self.scan(busy)
        self.assertEqual(len(calls),1)
        self.browser.assert_called_once_with(home_first=False)
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual((h["confirmed"],h["mobile_503"],h["retry_dates"]),(1,1,[]))
        self.assertGreaterEqual(h["recovery_wait_seconds"],monitor.BUSY_SWITCH_SECONDS)
        self.assertEqual(h["slot_audit"]["listed"],[list(ROW.values())])

    def test_explicit_retry_after_keeps_both_mobile_clients_quiet(self):
        def respond(calls):
            if calls[-1][0]=="23":
                return EMPTY
            raise HTTPError("offline",503,"busy",{"Retry-After":"3600"},None)
        with self.assertRaisesRegex(RuntimeError,"Incomplete full-range"):
            self.scan(respond,days=(23,24,25))
        self.browser.assert_not_called()
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(h["server_pauses"],1)
        self.assertEqual(h["recovery_wait_seconds"],0)
        self.assertEqual(h["transport_failed"],1)
        self.assertEqual(h["deferred_dates"],["2026-12-25"])
        self.assertEqual(h["retry_dates"],["2026-12-24","2026-12-25"])
        self.assertEqual(h["attempted"],2)
        Path("monitor_channel_health.json").write_text(json.dumps(h))
        with self.assertRaisesRegex(RuntimeError,"pause still in effect"):
            self.scan(lambda _:self.fail("request during hold"),days=(23,24,25),pair=True)
        with patch.object(monitor.time,"time",return_value=h["mobile_pause_until"]+1):
            calls=self.scan(lambda _:EMPTY,days=(23,24,25),pair=True)
        self.assertEqual([d for d,_,_ in calls],["25","24","23"])
        self.assertEqual(json.loads(Path("failed_dates.json").read_text()),[])

    def test_actions_gate_uses_only_saved_current_attempt(self):
        from save_monitor_state import require_complete_scan
        require_complete_scan()
        h={"run_id":os.getenv("GITHUB_RUN_ID"),"run_attempt":os.getenv("GITHUB_RUN_ATTEMPT"),
           "confirmed":54,"planned":64,"scan_status":"PARTIAL","retry_dates":[DAY]}
        path=Path("monitor_channel_health_run.json")
        path.write_text(json.dumps(h))
        with self.assertRaisesRegex(RuntimeError,"54/64"):
            require_complete_scan()
        # An explicitly out-of-range date alone never triggers an accelerated run.
        path.write_text(json.dumps(dict(h,retry_dates=[],outside_range=[DAY])))
        require_complete_scan()
        path.write_text(json.dumps(dict(h,run_attempt="another-attempt")))
        with self.assertRaisesRegex(RuntimeError,"another run"):
            require_complete_scan()
        path.write_text(json.dumps(dict(h,scan_status="CRITICAL",retry_dates=[])))
        with self.assertRaisesRegex(RuntimeError,"CRITICAL"):
            require_complete_scan()

    def test_queued_refresh_suppresses_only_newer_complete_delivery(self):
        import save_monitor_state as state
        path=Path("monitor_channel_health.json")
        t=int(Clock.now(JST).timestamp())
        path.write_text(json.dumps({"timestamp":t-1800}))
        good=dict(timestamp=t-40,started_at=t-120,planned=64,confirmed=64,retry_dates=[],
                  slot_audit=dict(report_sent=True),run_id="99")
        with patch.dict(os.environ,{"GITHUB_WORKFLOW":"Nagoya Badminton Monitor",
                        "GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_REF":"refs/heads/main"}), \
             patch.object(state.time,"time",return_value=t),patch.object(state.subprocess,"run"), \
             patch.object(state,"git") as git:
            for delta in ({},{"started_at":t-500},{"confirmed":63,"retry_dates":[DAY]},
                          {"slot_audit":{"report_sent":False}},{"unavailable_month_count":3}):
                git.reset_mock()
                git.return_value.stdout=json.dumps({**good,**delta})
                self.assertEqual(state.prepare_queued_scan(),bool(delta))
                self.assertEqual(any(c.args[0]=="restore" and "seen.json" in c.args for c in git.call_args_list),bool(delta))
            os.environ["BOOKING_SHARED_TEST"]="YES"
            git.return_value.stdout=json.dumps(good)
            self.assertTrue(state.prepare_queued_scan())
            git.side_effect=OSError("local fetch failed")
            self.assertTrue(state.prepare_queued_scan())

    def test_delivers_before_next_slow_date_then_patches_same_message(self):
        sent = threading.Event()
        def send(req, timeout):
            sent.set()
            return receipt()
        self.open.side_effect = send
        def scan(calls):
            if len(calls)==1:
                return SLOT
            self.assertTrue(sent.wait(2), "preview must precede the end of the scan")
            self.assertFalse(Path("snapshot_ready_run.json").exists())
            return EMPTY
        self.scan(scan, days=(23,24))
        post, edit = [c.args[0] for c in self.open.call_args_list]
        self.assertEqual([post.method,edit.method],["POST","PATCH"])
        self.assertEqual(parse_qs(urlsplit(post.full_url).query),{"wait":["true"],"thread_id":["777"]})
        self.assertTrue(edit.full_url.endswith("/messages/123456789?thread_id=777"))
        self.assertIn("市体育館競技場",json.loads(post.data)["content"])
        self.assertEqual(json.loads(post.data)["allowed_mentions"],{"users":["123"]})
        self.assertEqual(json.loads(edit.data)["allowed_mentions"],{"parse":[]})
        self.assertIn("市体育館競技場",json.loads(edit.data)["embeds"][0]["description"])
        self.assertIn(KEY,json.loads(Path("seen.json").read_text()))
        audit=json.loads(Path("monitor_channel_health_run.json").read_text())["slot_audit"]
        self.assertTrue(audit["report_sent"])
        self.assertEqual(audit["listed"],[list(ROW.values())])
        self.assertGreaterEqual(audit["first_alert_ack_ms"],0)

    def test_pair_and_multi_venue_preview_deduplicate(self):
        header = "<p>バドミントン 全地域 希望日：12月23日とその翌日 供用区分1：全供用 供用区分2：－－</p>"
        body = header + SLOT*2 + SLOT.replace("市体育館競技場","第二体育館")
        calls = self.scan(lambda calls: body if len(calls)==1 else EMPTY,days=(23,24),pair=True)
        self.assertEqual(calls[0][-1],"2")
        self.assertEqual(self.open.call_count,2)
        text=json.loads(self.open.call_args_list[0].args[0].data)["content"]
        self.assertEqual(text.count("市体育館競技場"),1)
        self.assertIn("第二体育館",text)
        self.assertIn("新增空场 2 条",text)

    def test_seen_slot_gets_only_the_summary(self):
        self.scan(lambda calls: SLOT,old={KEY:ROW})
        self.assertEqual(self.open.call_count,1)
        self.assertIn("新增 0 条",json.loads(self.open.call_args.args[0].data)["content"])

    def test_preview_rejected_still_sends_complete_report(self):
        self.open.side_effect=[HTTPError(WEBHOOK,400,"Rejected",{},None),receipt()]
        self.scan(lambda _:SLOT)
        self.assertEqual([c.args[0].method for c in self.open.call_args_list],["POST","POST"])
        self.assertIn(KEY,json.loads(Path("seen.json").read_text()))

    def test_failed_final_edit_never_marks_seen_or_posts_again(self):
        self.open.side_effect=[receipt(),TimeoutError(),TimeoutError()]
        with self.assertRaisesRegex(RuntimeError,"Discord monitoring report delivery failed"):
            self.scan(lambda _:SLOT,old={})
        self.assertEqual([c.args[0].method for c in self.open.call_args_list],["POST","PATCH","PATCH"])
        self.assertEqual(json.loads(Path("seen.json").read_text()),{})
        self.assertFalse(json.loads(Path("monitor_channel_health_run.json").read_text())["slot_audit"]["report_sent"])
        self.assertFalse(Path("snapshot_ready_run.json").exists())

    def test_uncertain_preview_does_not_duplicate_or_mark_seen(self):
        self.open.side_effect = TimeoutError()
        with self.assertRaisesRegex(RuntimeError,"Discord monitoring report delivery failed"):
            self.scan(lambda _:SLOT,old={})
        self.assertEqual(self.open.call_count,1)
        self.assertEqual(json.loads(Path("seen.json").read_text()),{})
        self.assertFalse(Path("snapshot_ready_run.json").exists())

    def test_receipt_must_match_and_attachment_update_preserves_thread(self):
        self.open.return_value=receipt("555")
        self.assertFalse(delivery.send_discord({"content":"ok","_full_report":"全部分月记录"},
                                              "test",message_id="111"))
        req=self.open.call_args.args[0]
        self.assertEqual(req.method,"PATCH")
        self.assertIn("全部分月记录".encode(),req.data)
        self.assertIn(b"monthly-vacancies.txt",req.data)
        self.assertNotIn("wait=",req.full_url)

    def test_snapshot_has_no_notification_or_supplemental_probe(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        with patch.object(desktop, "run") as probe:
            self.scan(lambda _: SLOT,snapshot=True)
            probe.assert_not_called()
        self.open.assert_not_called()
        self.assertFalse(Path("snapshot_ready_run.json").exists())

    def test_missing_slot_returns_on_second_query(self):
        calls=self.scan(lambda calls: COMPOUND if len(calls)==1 else SLOT,old={KEY:ROW})
        self.assertEqual(calls,[("23","05","1"),("23","07","1")])
        self.assertEqual(self.open.call_count,1)
        report=json.loads(self.open.call_args.args[0].data)
        self.assertIn("新增 0 条｜已消失 0 条",report["content"])
        self.assertIn(KEY,json.loads(Path("seen.json").read_text()))
        audit=json.loads(Path("monitor_channel_health_run.json").read_text())["slot_audit"]
        self.assertEqual(audit["recovered"],[list(ROW.values())])
        self.assertFalse(audit["new"])

    def test_supplemental_page_keeps_primary_ids_without_mixing_visible_rows(self):
        from monitor_identity_export import PATH
        from smart_live_test import public_pair
        import public_identity
        os.environ["PUBLIC_VACANCY_EXPORT"]="YES"
        name="第二体育館"
        primary=SLOT.replace(ROW["venue"],name)
        def identity(venue,number):
            return (DAY,venue,number,"05",ROW["time"],venue,ROW["area"])
        first=identity(name,"9901")
        second=identity(ROW["venue"],"9902")
        def extract(page,html,day):
            # A hidden form for another venue on the recheck page must not
            # contaminate the corresponding visible entry on the first page.
            return [first] if name in html else [second,identity(name,"9903")]
        with patch.object(public_identity,"sync_playwright"),patch.object(public_identity,"extract",side_effect=extract):
            self.scan(lambda c:primary if len(c)==1 else SLOT,old={KEY:ROW})
        evidence=[tuple(r) for r in json.loads(PATH.read_text())["rows"]]
        self.assertCountEqual(evidence,[first,second])
        self.assertEqual(public_pair(ROW,evidence),("9902","05"))
        self.assertEqual(public_pair(dict(ROW,venue=name),evidence),("9901","05"))
        with patch.object(public_identity,"sync_playwright"),patch.object(public_identity,"extract",
                side_effect=[[first],[second,identity(name,"9903")]]):
            self.scan(lambda c:primary if len(c)==1 else SLOT+primary,old={KEY:ROW})
        evidence=[tuple(r) for r in json.loads(PATH.read_text())["rows"]]
        self.assertIsNone(public_pair(dict(ROW,venue=name),evidence))

    def test_previous_night_listing_missing_from_confirmed_pair_uses_night_recheck(self):
        header="<p>バドミントン 全地域 希望日：12月23日とその翌日 供用区分1：全供用 供用区分2：－－</p>"
        other=SLOT.replace(ROW["venue"],"第二体育館")
        result=header+other+other.replace("23日","24日")
        calls=self.scan(lambda c:result if len(c)==1 else SLOT,days=(23,24),pair=True,old={KEY:ROW})
        self.assertEqual(calls,[("23","07","2"),("23","05","1")])
        audit=json.loads(Path("monitor_channel_health_run.json").read_text())["slot_audit"]
        self.assertEqual(audit["recovered"],[list(ROW.values())])
        self.assertFalse(audit["removed"])

    def test_recovered_date_bypasses_pair_without_replaying_or_alerting_daytime(self):
        coord=list(ROW.values())
        health={"timestamp":int(Clock.now(JST).timestamp())-900,
                "slot_audit":{"listed":[coord],"recovered":[coord]}}
        Path("monitor_channel_health.json").write_text(json.dumps(health))
        daytime=SLOT.replace("18:00-21:00","09:00-12:00")
        calls=self.scan(lambda c: SLOT+daytime if c[-1][0]=="23" else EMPTY,
                        days=(23,24),old={KEY:ROW},pair=True)
        self.assertEqual(calls,[("23","07","1"),("24","05","1")])
        run=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(run["slot_audit"]["listed"],[coord])
        self.assertFalse(run["slot_audit"]["new"])
        self.assertFalse(run["removal_rechecks"])
        self.assertEqual(run["single_first_since"],{DAY:health["timestamp"]})
        # The prior slot must never be restored without a current response.
        self.scan(lambda c: EMPTY,days=(23,24),old={KEY:ROW},pair=True)
        self.assertFalse(json.loads(Path("seen.json").read_text()))

    def test_single_first_expires_and_only_accepts_live_recoveries(self):
        now=Clock.now(JST)
        t=int(now.timestamp())
        coord=list(ROW.values())
        h=dict(single_first_since={DAY:t-7200,"2026-12-24":t-60},timestamp=t-1,
               slot_audit=dict(pair_recovered=[coord],listed=[]))
        self.assertFalse(monitor.single_first_dates(h,{DAY},now))
        h["slot_audit"]["listed"]=[coord]
        self.assertEqual(monitor.single_first_dates(h,{DAY},now),{DAY:t-1})
        h["timestamp"]=t+1
        self.assertFalse(monitor.single_first_dates(h,{DAY},now))

    def test_two_compounds_or_partial_response_cannot_erase_slots(self):
        other={**ROW,"venue":"第2体育館"}
        old={KEY:ROW,"|".join(other.values()):other}
        for second in (COMPOUND,EMPTY+"<a>次へ</a>","<p>空き照会可能期間外です。</p>"):
            with self.subTest(second=second):
                calls=self.scan(lambda calls: COMPOUND if len(calls)==1 else second,old=old)
                self.assertEqual(len(calls),2)
                self.assertEqual(json.loads(Path("seen.json").read_text()),old)
                e=json.loads(Path("monitor_date_evidence_run.json").read_text())
                self.assertEqual(e[DAY]["reason"],"pending_removal")
                report=json.loads(self.open.call_args.args[0].data)
                self.assertIn("空场 0 条",report["content"])
                self.assertIn("消失待复核 2 条",report["content"])

    def test_fresh_desktop_conflict_vetoes_removal(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        desk={"venue":ROW["venue"],"state":"EVIDENCE","at":int(Clock.now(JST).timestamp()),"dates":{},
              "comparison_dates":{DAY:{ROW["time"]:{"status":"AVAILABLE","count":2}}}}
        with patch.object(desktop,"run",return_value=desk) as probe:
            self.scan(lambda calls: EMPTY,old={KEY:ROW})
        self.assertEqual(probe.call_args.kwargs["max_probes"],1)
        self.assertEqual(json.loads(Path("seen.json").read_text()),{KEY:ROW})
        report=json.loads(self.open.call_args.args[0].data)
        self.assertIn("市体育館競技場 · 2面",report["embeds"][0]["description"])
        self.assertIn("消失待复核 1 条",report["content"])
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(h["comparison_queue"][0]["venue"],ROW["venue"])
        self.assertEqual(h["slot_audit"]["pending"],[list(ROW.values())])

    def test_showa_1224_overdue_survives_repeat_outage_and_clears_only_on_agreement(self):
        # Mobile positive and desktop zero in public run 50977734911.
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        name,day,slot = desktop.SHOWA[0],"2026-12-24",ROW["time"]
        listing = SLOT.replace("23日","24日").replace(ROW["area"],"昭和区").replace(ROW["venue"],name)
        queued = dict(date=day,time=slot,venue=name,at=t-1800)
        other = dict(queued,venue=desktop.SHOWA[1],at=t-900)
        prior = dict(timestamp=t-900,comparison_queue=[other,queued],deferred_dates=["2026-12-25"])
        Path("monitor_channel_health.json").write_text(json.dumps(prior))
        def mobile(calls):
            return listing if calls[-1][0]=="24" else EMPTY
        zero = dict(status="NO_VACANCY",count=0)
        for cell,at,expected in ((zero,t,True),(None,t,True),
                (dict(status="AVAILABLE",count=2),t-1,True),(dict(status="AVAILABLE",count=2),t,False)):
            with self.subTest(cell=cell,at=at):
                probe = dict(at=at,venue=name,state="EVIDENCE",dates={day:{slot:cell}}) if cell else None
                info = {"probes":[probe],"dates":{},"state":"EVIDENCE","venue":name} if probe else None
                with patch.object(desktop,"run",return_value=info) as run,patch.object(monitor.time,"time",return_value=t):
                    order=self.scan(mobile,days=(25,23,24))
                self.assertEqual(order[0][0],"24")
                self.assertEqual(order[0][1:3],("07","1"))
                self.assertLess(run.call_args_list[0].kwargs["priority"][name,day],0)
                h=json.loads(Path("monitor_channel_health_run.json").read_text())
                self.assertEqual(h["comparison_queue"],[queued,other] if expected else [other])
                self.assertEqual(h["comparison_overdue"],int(expected))
                report=json.loads(self.open.call_args.args[0].data)
                self.assertEqual("已满 30 分钟 1 条" in report["content"],expected)
                self.assertEqual("优先复核" in report["embeds"][0]["description"],expected)
                self.assertNotIn("电脑另见",report["content"])

    def test_early_calendar_extra_positive_survives_unqueried_mobile_date(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        Path("monitor_channel_health.json").write_text(json.dumps(dict(timestamp=t-900,
              desktop_service={"entry_503":1},deferred_dates=[DAY])))
        name = "中SC第2競技場"
        self.assertEqual(desktop.TARGETS[name],"中区")
        extra = "2026-12-25"
        cells = {extra:{ROW["time"]:dict(status="AVAILABLE",count=2)}}
        item = dict(venue=name,state="EVIDENCE",at=t,dates={},comparison_dates=cells)
        def response(calls):
            if calls[-1][0]=="23":
                return COMPOUND
            raise HTTPError("offline",503,"busy",{"Retry-After":"3600"},None)
        with patch.object(desktop,"run",return_value={**item,"probes":[item]}) as run, \
             patch.object(monitor.time,"time",return_value=t),self.assertRaisesRegex(RuntimeError,"Incomplete full-range"):
            self.scan(response,days=(23,24,25))
        run.assert_called_once()
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual((h["confirmed"],h["deferred_dates"],h["comparison_queue"]),(1,[extra],[]))
        self.assertEqual(h["slot_audit"]["listed"],[])
        report=json.loads(self.open.call_args.args[0].data)
        self.assertIn("电脑另见 1 条",report["content"])
        detail=report["embeds"][0]["description"]
        self.assertEqual(detail.count(name+" · 2面"),1)
        self.assertIn("12/25（星期五）",detail)
        self.assertNotIn("已确认日期暂无匹配空场",detail.split("2027年1月")[0])

    def test_healthy_sweep_moves_one_existing_probe_forward_without_extra_request(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        stamp = Clock(2026,12,1,9,tzinfo=JST)
        t=int(stamp.timestamp())
        Path("monitor_channel_health.json").write_text(json.dumps(dict(timestamp=t-900,scan_status="HEALTHY")))
        order=[]
        def mobile(calls):
            order.append(calls[-1][0])
            return COMPOUND
        def probe(*args,**opts):
            order.append("desktop")
            self.assertEqual(opts["max_probes"],1)
            item=dict(venue=ROW["venue"],state="QUERY_FAILED",dates={})
            return {**item,"probes":[item]}
        with patch.object(Clock,"now",return_value=stamp),patch.object(monitor.time,"time",return_value=t), \
             patch.object(desktop,"run",side_effect=probe) as run:
            self.scan(mobile,days=tuple(range(1,18)))
        run.assert_called_once()
        self.assertEqual((order.index("desktop"),len(order)),(14,18))
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual((h["confirmed"],h["desktop_early_reason"]),(17,"rotation"))

    def early_evidence(self, dates,first=DAY):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        stamp=int(Clock.now(JST).timestamp())
        prior=dict(timestamp=stamp-900,desktop_service={"entry_503":1},deferred_dates=[first])
        Path("monitor_channel_health.json").write_text(json.dumps(prior))
        probe=dict(venue="名東SC第2競技場",at=stamp,state="EVIDENCE",dates={},comparison_dates=dates)
        return patch.object(desktop,"run",return_value={**probe,"probes":[probe]})

    def test_meito_missing_evening_recovered_on_single_all_day_query(self):
        # The desktop-only two-court observation in run 50721053414.
        day="2026-12-22"
        row=dict(ROW,date=day,area="名東区",venue="名東SC第2競技場")
        listing=SLOT.replace("23日","22日").replace(ROW["area"],row["area"]).replace(ROW["venue"],row["venue"])
        cells = {day:{ROW["time"]:dict(status="AVAILABLE",count=2)}}
        with self.early_evidence(cells,day) as get:
            calls=self.scan(lambda c:listing if len(c)==3 else EMPTY,days=(22,23))
        get.assert_called_once()
        self.assertEqual(calls,[("22","05","1"),("23","05","1"),("22","07","1")])
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(h["desktop_mobile_rechecks"],{day:"checked"})
        self.assertEqual(h["slot_audit"]["desktop_recovered"],[list(row.values())])
        self.assertEqual((h["confirmed"],h["comparison_queue"]),(2,[]))
        self.assertEqual([call.args[0].method for call in self.open.call_args_list],["POST","PATCH"])
        payload=json.loads(self.open.call_args.args[0].data)
        self.assertNotIn("电脑另见",payload["content"])
        self.assertEqual(payload["embeds"][0]["description"].count(row["venue"]),1)
        self.assertIn(day,monitor.single_first_dates(h,{day},datetime.fromtimestamp(h["timestamp"],JST)))

    def test_unresolved_desktop_hint_retains_exact_venue_and_never_promotes_daytime(self):
        cells={DAY:{ROW["time"]:dict(status="AVAILABLE",count=2)}}
        daytime=SLOT.replace(ROW["time"],"09:00-12:00").replace(ROW["area"],"名東区").replace(
            ROW["venue"],"名東SC第2競技場")
        with self.early_evidence(cells):
            self.scan(lambda calls:daytime if len(calls)==3 else EMPTY,days=(23,24))
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertFalse(h["slot_audit"]["desktop_recovered"])
        self.assertFalse(h["slot_audit"]["listed"])
        self.assertEqual(h["comparison_queue"][0]["venue"],"名東SC第2競技場")
        payload=json.loads(self.open.call_args.args[0].data)
        self.assertIn("电脑另见 1 条",payload["content"])
        self.assertNotIn("09:00",payload["embeds"][0]["description"])

    def test_hints_share_removal_budget_one_per_date_and_do_not_clear_on_compound(self):
        available=dict(status="AVAILABLE",count=2)
        dates=tuple(range(21,28))
        cells={f"2026-12-{d}":{ROW["time"]:available} for d in dates}
        cells["2026-12-26"]["09:00-12:00"]=available
        old=dict(ROW,date="2026-12-27")
        with self.early_evidence(cells):
            calls=self.scan(lambda c:COMPOUND,days=dates,old={"|".join(old.values()):old})
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        repeated=[c[0] for c in calls[len(dates):]]
        self.assertEqual(repeated[0],"27")
        self.assertEqual(len(set(repeated)),len(repeated))
        self.assertEqual(len(repeated),monitor.MAX_FINAL_RETRIES)
        self.assertEqual(list(h["removal_rechecks"]),["2026-12-27"])
        self.assertEqual(list(h["desktop_mobile_rechecks"].values()).count("deferred"),3)
        self.assertEqual(len(h["comparison_queue"]),8)
        self.assertEqual(h["slot_audit"]["pending"],[list(old.values())])
        self.assertEqual(h["slot_audit"]["desktop_recovered"],[])

    def test_same_run_zero_resolves_only_exact_pending_slot_and_reopening_alerts(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        stamp=int(Clock.now(JST).timestamp())
        night=dict(date="2026-12-27",area="守山区",venue="守山SC第2競技場",time=ROW["time"])
        morning=dict(night,time="09:00-12:00")
        other=dict(night,venue="守山SC第1競技場")
        old={"|".join(r.values()):r for r in (night,morning,other)}
        key="|".join(night.values())
        desktop.STATE.write_text(json.dumps({other["venue"]:dict(at=stamp-60)}))
        queue=[dict(date=r["date"],venue=r["venue"],time=r["time"],at=stamp-600)
               for r in (night,morning)]
        Path("monitor_channel_health.json").write_text(json.dumps({"comparison_queue":queue}))
        cells={(night["date"],night["time"]):dict(status="NO_VACANCY",count=0)}
        with patch.object(monitor.time,"time",return_value=stamp), \
             patch.object(desktop,"query_calendar",return_value=("9901",cells)) as get:
            self.assertEqual(len(self.scan(lambda _:COMPOUND,days=(27,),old=old)),2)
        self.assertEqual(get.call_count,1)
        self.assertEqual(get.call_args.args[0],night["venue"])
        report=json.loads(self.open.call_args.args[0].data)
        self.assertIn("已消失 1 条｜消失待复核 2 条",report["content"])
        self.assertIn("电脑版确认 0 面",report["embeds"][0]["description"])
        self.assertEqual(json.loads(Path("seen.json").read_text()),{k:v for k,v in old.items() if k!=key})
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(h["comparison_queue"],[queue[1]])
        self.assertEqual(h["slot_audit"]["desktop_zero_removals"],[list(night.values())])
        self.assertEqual(h["slot_audit"]["removed"],[list(night.values())])
        self.assertEqual(h["pending_removal_dates"],[night["date"]])
        self.assertEqual(h["compound_dates"],[night["date"]])
        # A later listing must trigger a fresh preview, exactly once.
        listing=SLOT.replace("23日","27日").replace(ROW["area"],night["area"]).replace(ROW["venue"],night["venue"])
        os.environ["PUBLIC_DESKTOP_MONITOR"]="NO"
        self.open.reset_mock()
        self.scan(lambda _:listing,days=(27,))
        self.assertEqual([c.args[0].method for c in self.open.call_args_list],["POST","PATCH"])
        self.assertIn("新增空场 1 条",json.loads(self.open.call_args_list[0].args[0].data)["content"])

    def test_unproven_zero_or_incomplete_mobile_recheck_cannot_clear_history(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        zero=dict(status="NO_VACANCY",count=0)
        def probe(cell=zero, **kw):
            return dict({"venue":ROW["venue"],"at":t,"state":"EVIDENCE",
                         "dates":{DAY:{ROW["time"]:cell}}},**kw)
        desktop.STATE.write_text(json.dumps({ROW["venue"]:probe(at=t-1)}))
        for p in (None,probe(at=t-1),probe(at=t+1),probe(at=None),probe(state="QUERY_FAILED"),
                  probe(dict(zero,count=False)),probe(dict(zero,count=1)),
                  probe(dict(status="UNAVAILABLE_MARK",count=None)),probe(dict(status="UNPUBLISHED",count=None)),
                  probe(venue="東SC第1競技場"),probe(dates={DAY:{"09:00-12:00":zero}})):
            with self.subTest(probe=p), patch.object(desktop,"run",return_value=p):
                self.scan(lambda _:COMPOUND,old={KEY:ROW})
                self.assertEqual(json.loads(Path("seen.json").read_text()),{KEY:ROW})
        for second in (EMPTY+"<a>次へ</a>","<p>空き照会可能期間外です。</p>",SLOT):
            with self.subTest(second=second), patch.object(desktop,"run",return_value=probe()):
                self.scan(lambda calls:COMPOUND if len(calls)==1 else second,old={KEY:ROW})
                self.assertIn(KEY,json.loads(Path("seen.json").read_text()))
        wrong=dict(ROW,area="西区")
        with patch.object(desktop,"run",return_value=probe()):
            self.scan(lambda _:COMPOUND,old={"wrong":wrong})
            self.assertEqual(json.loads(Path("seen.json").read_text()),{"wrong":wrong})

    def test_zero_does_not_retire_seen_before_discord_receipt(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        cells={DAY:{ROW["time"]:dict(status="NO_VACANCY",count=0)}}
        desk=dict(at=t,venue=ROW["venue"],state="EVIDENCE",dates=cells)
        with patch.object(desktop,"run",return_value=desk), patch.object(monitor,"send_discord",return_value=False):
            with self.assertRaisesRegex(RuntimeError,"delivery failed"):
                self.scan(lambda _:COMPOUND,old={KEY:ROW})
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertFalse(h["slot_audit"]["report_sent"])
        self.assertEqual(h["slot_audit"]["desktop_zero_removals"],[list(ROW.values())])
        self.assertEqual(json.loads(Path("seen.json").read_text()),{KEY:ROW})
        self.assertFalse(Path("snapshot_ready_run.json").exists())

    def test_healthy_date_sweep_still_checks_compound_evidence(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        with patch.object(desktop,"run",return_value=None) as probe:
            self.scan(lambda calls:COMPOUND)
        self.assertEqual(probe.call_args.args[0],{DAY})
        self.assertEqual(probe.call_args.kwargs["max_probes"],1)
        e = json.loads(Path("monitor_date_evidence_run.json").read_text())
        self.assertEqual(e[DAY]["reason"],"compound_empty")

    def test_desktop_pause_does_not_block_mobile_or_discord(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        os.environ["GITHUB_STEP_SUMMARY"]="step.md"
        t=int(time.time())
        desktop.STATE.write_text(json.dumps({ROW["venue"]:dict(at=t-30,state="QUERY_FAILED",
                                   diagnostic=dict(stage="entry",pause_until=t+280))}))
        with patch.object(desktop,"query_calendar",side_effect=AssertionError("desktop should wait")):
            self.scan(lambda _: COMPOUND)
        health=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertTrue(health["slot_audit"]["report_sent"])
        self.assertEqual(health["confirmed"],1)
        self.assertEqual(health["desktop_service"]["paused"],1)
        self.assertIn("SERVICE_PAUSED",Path("step.md").read_text())
        self.assertFalse(desktop.RUN_STATE.exists())

    def test_mobile_recovery_does_not_depend_on_failing_homepage(self):
        # The form remains available when the official static home page is down.
        pages=[]
        submissions=[]
        clock=[100.0]
        def advance(delay):
            clock[0]+=delay
        def fetch(opener,path,fields=None):
            if path=="sps04001":
                pages.append("form")
                return ('<form name="user"><input name="syumoku" value="024"></form>'
                        '<select name="month"><option value="12">12</option></select>')
            if path==monitor.browser_fallback.HOME:
                pages.append("home")
                raise HTTPError(path,503,"busy",{},None)
            self.assertEqual(path,"sps04002")
            submissions.append(fields["day"])
            if len(submissions)==1:
                raise TimeoutError()
            return "<p>空き検索結果</p>"+EMPTY
        self.browser.side_effect=None
        self.browser.return_value.query.side_effect=RuntimeError("Public homepage HTTP 503")
        days=[date(2026,12,d) for d in (23,24,25,26)]
        with patch.object(monitor,"coverage_plan",return_value=days), \
             patch.object(monitor,"fetch",side_effect=fetch), \
             patch.object(monitor.time,"monotonic",side_effect=lambda:clock[0]), \
             patch.object(monitor.time,"sleep",side_effect=advance):
            monitor.main()
        self.assertEqual(pages,["form","home","form"])
        self.assertEqual([x.kwargs["home_first"] for x in self.browser.call_args_list],[True,False])
        self.assertEqual(set(submissions[1:]),{"23","24","25","26"})
        health=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual(health["direct_refreshes"],1)
        self.assertEqual(health["confirmed"],4)
        self.assertFalse(health["retry_dates"])
        self.assertGreaterEqual(health["recovery_wait_seconds"],monitor.channel_cooldown(2))
        self.assertTrue(health["slot_audit"]["report_sent"])

    def test_last_retry_waits_for_cooldown_once_only_when_budget_allows(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        self.browser.side_effect=None
        self.browser.return_value.query.side_effect=TimeoutError()
        for budget,recovers in ((660,True),(660,False),(60,True)):
            with self.subTest(budget=budget,recovers=recovers):
                monitor.FAILED_STATE.write_text("[]")
                elapsed=[0.]
                def advance(seconds):
                    elapsed[0]+=seconds
                def respond(calls):
                    if calls[-1][0]=="23":
                        return EMPTY
                    if recovers and elapsed[0]>=monitor.channel_cooldown(2):
                        return EMPTY
                    raise TimeoutError()
                with patch.object(monitor,"SCAN_BUDGET_SECONDS",budget), \
                     patch.object(monitor.time,"monotonic",side_effect=lambda:100+elapsed[0]), \
                     patch.object(monitor.time,"sleep",side_effect=advance), \
                     patch.object(desktop,"run",return_value=None):
                    calls=self.scan(respond,days=(23,24))
                h=json.loads(Path("monitor_channel_health_run.json").read_text())
                waited=budget==660
                self.assertEqual([c[0] for c in calls],["23","24","24"]+(["24"] if waited else []))
                self.assertEqual(h["confirmed"],2 if waited and recovers else 1)
                self.assertEqual(h["retry_dates"],[] if waited and recovers else ["2026-12-24"])
                self.assertEqual(h["final_retry_confirmed"],int(waited and recovers))
                self.assertGreaterEqual(elapsed[0],30 if waited else 0)
                self.assertLess(elapsed[0],31 if waited else 1)

    def test_move_one_desktop_probe_after_priority_before_regular_dates(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        prior={"timestamp":t-900,"desktop_service":{"entry_503":2,"calendars":0},
               "deferred_dates":["2026-12-24"]}
        Path("monitor_channel_health.json").write_text(json.dumps(prior))
        order=[]
        def mobile(calls):
            order.append(calls[-1][0])
            return COMPOUND
        def probe(days,previous,today,deadline,**opts):
            order.append("desktop")
            self.assertEqual(opts["max_probes"],1)
            self.assertEqual(days,{"2026-12-24"})
            self.assertEqual(opts["allowed_days"],{DAY,"2026-12-24","2026-12-25"})
            item=dict(venue=ROW["venue"],state="QUERY_FAILED",dates={},
                      diagnostic={"entry_attempts":[{"http":503},{"http":503}]})
            return {**item,"probes":[item]}
        with patch.object(desktop,"run",side_effect=probe) as run:
            self.scan(mobile,days=(23,24,25))
        run.assert_called_once()
        self.assertEqual(order,["24","desktop","23","25"])
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertTrue(h["desktop_early_attempt"])
        self.assertEqual((h["confirmed"],h["desktop_service"]["entry_503"]),(3,2))

    def test_cooled_overdue_venue_leaves_one_early_rotation_available(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        stamp=Clock(2026,12,1,9,tzinfo=JST)
        t=int(stamp.timestamp())
        queued=dict(date="2026-12-02",time=ROW["time"],venue=desktop.SHOWA[0],at=t-3000)
        prior=dict(timestamp=t-900,scan_status="HEALTHY",comparison_queue=[queued])
        Path("monitor_channel_health.json").write_text(json.dumps(prior))
        desktop.STATE.write_text(json.dumps({queued["venue"]:dict(at=t-500)}))
        order=[]
        def calendar(name,start,deadline,**kwargs):
            self.assertNotEqual(name,queued["venue"])
            order.append("desktop")
            return "9901",{(start.isoformat(),ROW["time"]):dict(status="NO_VACANCY",count=0)}
        def mobile(calls):
            order.append(calls[-1][0])
            return COMPOUND
        with patch.object(Clock,"now",return_value=stamp),patch.object(monitor.time,"time",return_value=t), \
             patch.object(desktop,"query_calendar",side_effect=calendar) as get:
            self.scan(mobile,days=tuple(range(1,18)))
        get.assert_called_once()
        self.assertEqual(order.index("desktop"),14)
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertEqual((h["confirmed"],h["desktop_early_reason"],h["comparison_queue"]),(17,"rotation",[queued]))

    def test_early_probe_failure_never_replays_or_interrupts_mobile(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        prior=dict(timestamp=int(Clock.now(JST).timestamp())-600,desktop_service={"entry_timeouts":2})
        Path("monitor_channel_health.json").write_text(json.dumps(prior))
        with patch.object(desktop,"run",side_effect=TimeoutError()) as run:
            self.scan(lambda c:COMPOUND,days=(23,24,25))
        run.assert_called_once()
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertTrue(h["desktop_early_attempt"])
        self.assertTrue(h["slot_audit"]["report_sent"])
        self.assertEqual(h["confirmed"],3)

    def test_persistently_missing_inae_gets_one_early_calendar_without_prior_outage(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        venue="稲永SC第1競技場"
        self.assertEqual(desktop.TARGETS[venue],"港区")
        row=dict(ROW,venue=venue,area="港区")
        prior=dict(timestamp=t-900,desktop_service={"calendars":1},pending_removal_dates=[DAY])
        Path("monitor_channel_health.json").write_text(json.dumps(prior))
        order=[]
        def calendar(name,start,deadline,**kwargs):
            order.append(name)
            return "9901",{(DAY,ROW["time"]):dict(status="NO_VACANCY",count=0)}
        def mobile(calls):
            order.append(calls[-1][0])
            return COMPOUND if calls[-1][0]=="23" else EMPTY
        with patch.object(monitor.time,"time",return_value=t), \
             patch.object(desktop,"query_calendar",side_effect=calendar):
            self.scan(mobile,days=(24,23,25),old={"|".join(row.values()):row})
        self.assertEqual(order,["23",venue,"24","25","23"])
        h=json.loads(Path("monitor_channel_health_run.json").read_text())
        self.assertTrue(h["desktop_early_attempt"])
        self.assertEqual((h["confirmed"],h["desktop_service"]["probes"]),(3,1))
        self.assertEqual(h["slot_audit"]["desktop_zero_removals"],[list(row.values())])

    def test_cooled_or_relisted_pending_slot_does_not_trigger_unrelated_early_probe(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        t=int(Clock.now(JST).timestamp())
        for listed,age in ((False,900),(True,900),(False,1801)):
            with self.subTest(listed=listed,age=age):
                prior=dict(timestamp=t-age,desktop_service={"calendars":1},pending_removal_dates=[DAY])
                Path("monitor_channel_health.json").write_text(json.dumps(prior))
                cooled=not listed and age==900
                desktop.STATE.write_text(json.dumps({ROW["venue"]:dict(at=t-30)} if cooled else {}))
                order=[]
                def calendar(name,start,deadline,**kwargs):
                    order.append(name)
                    return "9901",{(DAY,ROW["time"]):dict(status="NO_VACANCY",count=0)}
                def mobile(calls):
                    order.append(calls[-1][0])
                    return SLOT if listed and calls[-1][0]=="23" else COMPOUND
                with patch.object(monitor.time,"time",return_value=t), \
                     patch.object(desktop,"query_calendar",side_effect=calendar) as query:
                    self.scan(mobile,days=(24,23),old={KEY:ROW})
                self.assertEqual(order[:2],["23","24"])
                self.assertEqual(query.call_count,1)
                if cooled:
                    self.assertNotEqual(order[-1],ROW["venue"])
                h=json.loads(Path("monitor_channel_health_run.json").read_text())
                self.assertFalse(h["desktop_early_attempt"])
                self.assertEqual(h["confirmed"],2)

    def test_recent_success_or_old_outage_keeps_ordinary_probe_order(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        for age,calendars in ((300,1),(1801,0)):
            prior=dict(timestamp=int(Clock.now(JST).timestamp())-age,
                       desktop_service={"entry_503":1,"calendars":calendars})
            Path("monitor_channel_health.json").write_text(json.dumps(prior))
            order=[]
            def probe(*args,**kwargs):
                order.append("desktop")
            with patch.object(desktop,"run",side_effect=probe):
                self.scan(lambda c:order.append(c[-1][0]) or COMPOUND,days=(23,24))
            self.assertEqual(order,["23","24","desktop"])

    def test_desktop_priority_budget_and_safe_failure(self):
        now=20000
        venue=ROW["venue"]
        def probe(name,start,deadline,*,diagnostic):
            self.assertEqual(name,venue)
            self.assertEqual(deadline,125)
            diagnostic.update(stage="sport_filter",http=503)
            raise RuntimeError("sensitive raw data")
        with patch.object(desktop,"query_calendar",side_effect=probe) as q, \
             patch.object(desktop.time,"time",return_value=now), \
             patch.object(desktop.time,"monotonic",return_value=100):
            self.assertIsNone(desktop.run({DAY},{},date(2026,12,20),124))
            q.assert_not_called()
            result=desktop.run({DAY},{},date(2026,12,20),200,priority={(venue,DAY):0},max_probes=3)
            self.assertEqual(q.call_count,1)
        self.assertEqual(result["state"],"QUERY_FAILED")
        self.assertEqual(result["diagnostic"]["stage"],"sport_filter")
        self.assertEqual(result["diagnostic"]["http"],503)
        saved=desktop.RUN_STATE.read_text()
        self.assertNotIn("sensitive raw data",saved)
        self.assertEqual(desktop.merge_state({},json.loads(saved),now)[venue]["diagnostic"],
                         result["diagnostic"])


class EntryRecovery(unittest.TestCase):
    """No live network. Timings and server responses are controlled here."""
    def setUp(self):
        self.t=0
        self.start=1800000000
        self.context=MagicMock()
        self.trace={}
        self.waits=[]
        self.pages=[]
        self.calls=[]
        stack=contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.chdir(stack.enter_context(tempfile.TemporaryDirectory())))
        stack.enter_context(patch("socket.socket",side_effect=AssertionError("network forbidden")))
        stack.enter_context(patch.object(desktop.time,"time",side_effect=lambda:self.start+self.t))
        stack.enter_context(patch.object(desktop.time,"monotonic",side_effect=lambda:self.t))
        stack.enter_context(patch.object(desktop.time,"sleep",side_effect=self.wait))

    def wait(self,seconds):
        self.waits.append(seconds)
        self.t+=seconds

    def entry(self,status,*,hint=None,url=desktop.ENTRY):
        page=MagicMock()
        page.url=url
        def goto(address,**kwargs):
            self.assertEqual(address,desktop.ENTRY)
            self.assertGreater(kwargs["timeout"],0)
            self.assertLessEqual(self.t+kwargs["timeout"]/1000,25)
            self.calls.append(kwargs["timeout"])
            if isinstance(status,Exception):
                self.t+=kwargs["timeout"]/1000
                raise status
            headers={"retry-after":hint} if hint is not None else {}
            return MagicMock(status=status,url=url,headers=headers)
        page.goto.side_effect=goto
        self.pages.append(page)
        return page

    def run_entry(self,deadline=25):
        self.context.new_page.side_effect=self.pages
        return desktop.open_entry(self.context,deadline,self.trace)

    def test_503_retries_only_entry_and_preserves_time_for_forms(self):
        first=self.entry(503)
        second=self.entry(200)
        self.assertIs(self.run_entry(),second)
        self.assertEqual(self.waits,[6])
        first.close.assert_called_once_with()
        self.assertEqual([a["http"] for a in self.trace["entry_attempts"]],[503,200])
        self.assertNotIn("pause_until",self.trace)
        self.assertNotIn("reason",self.trace)

    def test_entry_retry_wait_shrinks_only_if_no_server_hint(self):
        self.entry(503)
        ok=self.entry(200)
        self.assertIs(self.run_entry(deadline=10),ok)
        self.assertEqual(self.waits,[4])
        self.assertEqual(self.calls,[10000,3000])

    def test_timeout_then_recovery_inside_one_budget(self):
        self.entry(desktop.BrowserTimeout("private diagnostic"))
        ok=self.entry(200)
        self.assertIs(self.run_entry(),ok)
        self.assertEqual(self.calls,[10000,8000])
        self.assertEqual(self.waits,[4])
        self.assertTrue(self.trace["entry_attempts"][0]["timeout"])
        self.assertNotIn("private",json.dumps(self.trace))

    def test_exhausted_timeout_opens_only_the_desktop_circuit(self):
        self.entry(TimeoutError())
        self.entry(TimeoutError())
        with self.assertRaises(TimeoutError):
            self.run_entry()
        self.assertEqual(self.t,22)
        self.assertEqual(self.trace["reason"],"timeout")
        self.assertEqual(self.trace["pause_until"],self.start+22+300)
        coverage={"_connection_circuits":{"mobile":{"until":42}}}
        desktop.share_desktop_pause(coverage,time.time(),self.trace)
        self.assertEqual(coverage["_connection_circuits"]["mobile"],{"until":42})
        self.assertEqual(coverage["_connection_circuits"]["desktop"]["until"],self.trace["pause_until"])

    def test_502_504_no_third_request_or_hidden_form_retry(self):
        self.entry(502)
        self.entry(504)
        self.entry(200)
        with self.assertRaises(RuntimeError):
            self.run_entry()
        self.assertEqual(len(self.calls),2)
        self.assertEqual(self.trace["http"],504)
        self.assertGreater(self.trace["pause_until"],time.time())

    def test_retry_after_seconds_and_http_date(self):
        from email.utils import formatdate
        self.entry(503,hint="4")
        self.entry(503,hint=formatdate(self.start+900,usegmt=True))
        with self.assertRaises(RuntimeError):
            self.run_entry()
        self.assertEqual(self.waits,[4])
        self.assertEqual(self.trace["pause_until"],self.start+900)

    def test_long_retry_after_never_consumes_scan_budget(self):
        self.entry(503,hint="3600")
        with self.assertRaises(RuntimeError):
            self.run_entry()
        self.assertEqual(self.waits,[])
        self.assertEqual(self.trace["pause_until"],self.start+3600)
        self.assertEqual(len(self.calls),1)

    def test_insufficient_remaining_budget_skips_recovery(self):
        self.entry(503)
        with self.assertRaises(RuntimeError):
            self.run_entry(deadline=7)
        self.assertEqual(self.waits,[])
        self.assertEqual(len(self.calls),1)

    def test_invalid_retry_after_fails_closed(self):
        self.entry(503,hint="later")
        with self.assertRaises(RuntimeError):
            self.run_entry()
        self.assertFalse(self.waits)

    def test_403_429_and_wrong_url_do_not_retry(self):
        for status,url in ((403,desktop.ENTRY),(429,desktop.ENTRY),(503,desktop.RESULT),(200,desktop.RESULT)):
            with self.subTest(status=status,url=url):
                self.trace={}
                self.pages=[]
                self.entry(status,hint="700",url=url)
                with self.assertRaises(RuntimeError):
                    self.run_entry()
                if status in (403,429):
                    self.assertEqual(self.trace["pause_until"],self.start+700)
        self.assertEqual(self.waits,[])
        self.assertEqual(len(self.calls),4)

    def test_failure_after_post_does_not_trigger_entry_retry(self):
        self.entry(200)
        self.run_entry()
        with self.assertRaises(RuntimeError):
            desktop.check_form_response(MagicMock(status=503,headers={"retry-after":"3600"}),self.trace)
        self.assertEqual(self.trace["pause_until"],self.start+3600)
        self.assertFalse(self.waits)
        self.assertEqual(len(self.calls),1)

    def test_outage_does_not_penalize_venue_or_erase_evidence(self):
        venue=ROW["venue"]
        old={venue:dict(at=self.start-1850,failures=23,state="QUERY_FAILED",diagnostic={"stage":"entry"},
                        dates={DAY:{ROW["time"]:dict(status="NO_VACANCY",count=0)}})}
        desktop.STATE.write_text(json.dumps(old))
        def down(name,day,deadline,*,diagnostic):
            self.assertEqual(name,venue)
            diagnostic.update(stage="entry",http=503,entry_attempts=[{"http":503},{"http":503}])
            raise RuntimeError("hide this text")
        def scan():
            return desktop.run({DAY},{},date(2026,12,20),2200,priority={(venue,DAY):0},max_probes=3)
        with patch.object(desktop,"query_calendar",side_effect=down) as get:
            result=scan()
            self.assertEqual(result["state"],"QUERY_FAILED")
            self.assertEqual(result["failures"],0)
            self.assertNotIn("hide this text",desktop.RUN_STATE.read_text())
            new=desktop.merge_state(old,json.loads(desktop.RUN_STATE.read_text()),time.time())
            self.assertEqual(new[venue]["calendar"][DAY][ROW["time"]]["count"],0)
            desktop.STATE.write_text(json.dumps(new))
            self.t+=299
            self.assertEqual(scan()["state"],"SERVICE_PAUSED")
            get.assert_called_once()
            coverage={}
            self.assertEqual(desktop.share_desktop_pause(coverage,time.time()),self.start+300)
            self.t+=1
            self.assertFalse(desktop.service_pause_until(new,time.time()))
            self.assertNotEqual(desktop.plan({DAY},{},new,date(2026,12,20),time.time(),
                                            priority={(venue,DAY):0})[0],venue)
            self.t+=1500
            self.assertEqual(desktop.plan({DAY},{},new,date(2026,12,20),time.time(),
                                         priority={(venue,DAY):0})[0],venue)

    def test_only_a_valid_calendar_counts_as_recovered(self):
        def calendar(venue,start,deadline,*,diagnostic):
            diagnostic.update(entry_attempts=[{"http":503},{"http":200}])
            return "1401",{(DAY,ROW["time"]):dict(status="NO_VACANCY",count=0)}
        with patch.object(desktop,"query_calendar",side_effect=calendar) as get:
            info=desktop.run({DAY},{},date(2026,12,20),200,max_probes=3)
            self.assertEqual(get.call_count,1)
        summary=desktop.probe_summary(info)
        self.assertEqual((summary["entry_503"],summary["retries"],summary["recovered"]),(1,1,1))
        info["probes"][0]["state"]="NO_EXACT_EVIDENCE"
        self.assertEqual(desktop.probe_summary(info)["recovered"],0)

    def test_venue_parse_errors_keep_separate_backoff(self):
        venue=ROW["venue"]
        old={venue:dict(at=self.start-1900,failures=3,state="QUERY_FAILED",diagnostic={"stage":"venue"})}
        self.assertNotEqual(desktop.plan({DAY},{},old,date(2026,12,20),time.time(),
                                        priority={(venue,DAY):0})[0],venue)
        self.assertFalse(desktop.service_pause_until(old,time.time()))


class DesktopBrowserReplay(unittest.TestCase):
    """Exercise Chromium with local responses only. No request reaches the site."""
    def test_guarded_desktop_flow(self):
        from playwright.sync_api import BrowserType, Route, sync_playwright
        chrome = shutil.which("google-chrome") or shutil.which("chromium-browser")
        if not chrome:
            with sync_playwright() as pw:
                chrome = pw.chromium.executable_path
            if not Path(chrome).is_file():
                self.skipTest("Chromium unavailable on this runner")
        launch = BrowserType.launch

        def local_browser(browser, **kwargs):
            return launch(browser, executable_path=chrome, **kwargs)

        def hidden(fields):
            return "".join(f'<input type="hidden" name="{n}" value="{v}">' for n,v in fields.items())

        sport = '<option value="024">バドミントン</option>'
        fields = dict.fromkeys(desktop.FILTER_KEYS - {"syumoku"}, "")
        fields.update(syorikbn="05", shselect="2", smselect="3")
        entry = ('<form name="user" method="post">' + hidden(fields) +
                 '<select name="syumoku" onchange="this.form.submit()"><option value="000"></option>' +
                 sport + '</select></form>')
        choices = {"sisetu":"1401", "month":"12", "day":"04", "time":"1"}
        fields = dict.fromkeys(desktop.RESULT_KEYS - set(choices) - {"syumoku"}, "")
        fields.update(rimon="12",riday="04",sub0="0")
        venue = "東SC第1競技場"
        form = ('<form name="user" method="post" action="sps05002">' + hidden(fields) +
                '<select name="syumoku">' + sport + '</select>')
        for name, value in choices.items():
            label = venue if name == "sisetu" else value
            form += f'<select name="{name}"><option value="{value}">{label}</option></select>'
        form += '</form><script>function Check() { document.user.submit() }</script>'
        result = ('<form name="SP050030" action="sps05003">' +
                  hidden(dict(sisetu="1401",kyocd="02",rimd="20261204",syumoku="024")) +
                  '</form><table><tr><td>12月</td><td>4</td></tr><tr><td></td><td>金</td></tr>' +
                  '<tr><td>09:00-12:00</td><td><a href="javascript:document.SP050030.submit()">3</a></td></tr></table>')
        requests = []
        def local_only(route):
            requests.append((route.request.method, route.request.url))
            route.fulfill(content_type="text/html; charset=utf-8",body=[entry,form,result][len(requests)-1])
        trace = {}
        with patch.object(BrowserType,"launch",local_browser), patch.object(Route,"continue_",local_only):
            selected, cells = desktop.query_calendar(venue,date(2026,12,4),time.monotonic()+25,diagnostic=trace)
        self.assertEqual(requests,[("GET",desktop.ENTRY),("POST",desktop.ENTRY),("POST",desktop.RESULT)])
        self.assertEqual(trace["cells"],1)
        exact = desktop.summarize(cells,selected,{"2026-12-04"})
        self.assertEqual(exact["2026-12-04"]["09:00-12:00"], {"status":"AVAILABLE","count":3})
        print("OFFLINE DESKTOP CHROMIUM REPLAY PASSED",flush=True)
        requests.clear()
        with sync_playwright() as engine, patch.object(Route,"continue_",local_only):
            browser=engine.chromium.launch(executable_path=chrome)
            try:
                mobile=browser.new_context()
                page=mobile.new_page()
                page.set_content("<p>public mobile session</p>")
                selected,cells=desktop.query_calendar(venue,date(2026,12,4),time.monotonic()+25,
                                                      shared_browser=browser)
                self.assertEqual(browser.contexts,[mobile])
                self.assertEqual(page.locator("p").inner_text(),"public mobile session")
                self.assertEqual(desktop.summarize(cells,selected,{"2026-12-04"}),exact)
            finally:
                browser.close()
        print("OFFLINE ISOLATED DESKTOP CONTEXT PASSED",flush=True)

        # An actual Chromium navigation must recover without resubmitting
        # either form. A 503 on the POST must end the attempt immediately.
        for failure in ("entry","filter"):
            with self.subTest(failure=failure):
                requests.clear()
                trace={}
                def transient(route):
                    n=len(requests)
                    requests.append((route.request.method,route.request.url))
                    if n==(0 if failure=="entry" else 1):
                        route.fulfill(status=503,content_type="text/html",body="<p>Busy</p>")
                    else:
                        index=n-1 if failure=="entry" else n
                        route.fulfill(content_type="text/html; charset=utf-8",body=[entry,form,result][index])
                with patch.object(BrowserType,"launch",local_browser), patch.object(Route,"continue_",transient):
                    if failure=="entry":
                        selected,cells=desktop.query_calendar(venue,date(2026,12,4),time.monotonic()+25,diagnostic=trace)
                        self.assertEqual(requests,[("GET",desktop.ENTRY)]*2+[
                            ("POST",desktop.ENTRY),("POST",desktop.RESULT)])
                        self.assertEqual([a["http"] for a in trace["entry_attempts"]],[503,200])
                        self.assertEqual(desktop.summarize(cells,selected,{"2026-12-04"}),exact)
                    else:
                        with self.assertRaises(RuntimeError):
                            desktop.query_calendar(venue,date(2026,12,4),time.monotonic()+25,diagnostic=trace)
                        self.assertEqual(requests,[("GET",desktop.ENTRY),("POST",desktop.ENTRY)])
                        self.assertEqual(trace["http"],503)
                        self.assertIn("pause_until",trace)
        print("OFFLINE CHROMIUM ENTRY RECOVERY AND NO POST REPLAY PASSED",flush=True)


if __name__ == "__main__":
    unittest.main()
