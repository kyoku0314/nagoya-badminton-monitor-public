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
        desk={"venue":ROW["venue"],"state":"EVIDENCE","dates":{},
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

    def test_healthy_date_sweep_still_checks_compound_evidence(self):
        os.environ["PUBLIC_DESKTOP_MONITOR"]="YES"
        with patch.object(desktop,"run",return_value=None) as probe:
            self.scan(lambda calls:COMPOUND)
        self.assertEqual(probe.call_args.args[0],{DAY})
        self.assertEqual(probe.call_args.kwargs["max_probes"],1)
        e = json.loads(Path("monitor_date_evidence_run.json").read_text())
        self.assertEqual(e[DAY]["reason"],"compound_empty")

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


if __name__ == "__main__":
    unittest.main()
