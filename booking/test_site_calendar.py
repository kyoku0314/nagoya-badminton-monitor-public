import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from datetime import date, datetime, timedelta, timezone
from site_calendar import (JST, monitor_plan, query_days, query_end, year_end_closed,
                           coverage_plan, coverage_stats, monthly_run_stats, release_stamp)


class CalendarTests(unittest.TestCase):
    def test_official_window_compound_empty_rejects_explicit_mismatch(self):
        import monitor
        now = datetime(2026,12,17,14,tzinfo=JST)
        day = date(2027,1,24)
        def status(header, target=day, months=(12,1,2), whole=True):
            page = monitor.Parser()
            page.feed("<p>空き検索結果</p><p>"+header+"</p><p>空き施設がないか、空き照会可能期間外です。</p>")
            return monitor.monitor_result_status(page,target,now=now,offered_months=months,whole=whole)
        header = "バドミントン 全地域 希望日：01月24日 供用区分１：全供用 供用区分２：－－"
        self.assertEqual(status(header),"confirmed")
        self.assertEqual(status(header.replace("24日","25日")),"invalid")
        self.assertEqual(status(header.replace("全地域","東区")),"invalid")
        self.assertEqual(status(header,months=(12,2)),"ambiguous")
        self.assertEqual(status(header,whole=False),"invalid")
        self.assertEqual(status(header.replace("01月24日","03月01日"),target=date(2027,3,1),months=(3,)),"ambiguous")
        self.assertEqual(status(""),"confirmed")

    def test_pair_results_date_assignment(self):
        import monitor
        first, second = date(2027,2,1), date(2027,2,2)
        page = monitor.Parser()
        page.text = ["空き検索結果","バドミントン 全地域 希望日：02月01日とその翌日 供用区分1：全供用 供用区分2：－－"]
        for day, venue, slot in [(1,"NGKスポーツ第2競技場","15:00-18:00"),(2,"天白SC第1競技場","18:00-21:00")]:
            page.text.extend(["No.","地域","天白区","施設",venue,"月日",f"2月{day}日","供用区分",slot])
        result = monitor.parse_pair_results(page,first,second,whole=True)
        self.assertEqual(result[first.isoformat()],[])
        self.assertEqual(result[second.isoformat()][0]["venue"],"天白SC第1競技場")
        self.assertEqual(result[second.isoformat()][0]["date"],second.isoformat())
        page.text[-3] = "2月3日"
        with self.assertRaises(ValueError):
            monitor.parse_pair_results(page,first,second,whole=True)
        page.text = ["空き検索結果","バドミントン 全地域 希望日：02月01日 供用区分1：夜間 供用区分2：－－","空き施設がないか、空き照会可能期間外です。"]
        with self.assertRaises(ValueError):
            monitor.parse_pair_results(page,first,second,whole=False)
        self.assertEqual(monitor.pair_query_dates([first,second,date(2027,2,28),date(2027,3,1)]),[(first,second),(date(2027,2,28),),(date(2027,3,1),)])


    def test_pair_priority_and_missing_date(self):
        import monitor
        days = [date(2027,2,d) for d in (4,2,1,3,6,5)]
        groups = monitor.pair_query_dates(days)
        self.assertEqual(groups, [(date(2027,2,3),date(2027,2,4)),
                                  (date(2027,2,1),date(2027,2,2)),
                                  (date(2027,2,5),date(2027,2,6))])
        page = monitor.Parser()
        page.text = ["空き検索結果","バドミントン 全地域 希望日：02月05日とその翌日 供用区分1：全供用 供用区分2：－－",
                     "No.","地域","天白区","施設","天白SC第1競技場","月日","2月5日","供用区分","18:00-21:00"]
        rows = monitor.parse_pair_results(page,date(2027,2,5),date(2027,2,6),whole=True)
        self.assertEqual(set(rows), {"2027-02-05"})
        self.assertNotIn("2027-02-06", rows)
        page.text[page.text.index("月日") + 1] = "2月6日"
        page.text[-1] = "09:00-12:00"
        rows = monitor.parse_pair_results(page,date(2027,2,5),date(2027,2,6),whole=True)
        self.assertEqual(rows["2027-02-06"][0]["time"],"09:00-12:00")

    def test_booking_script_imports(self):
        # Match Python's script startup: booking/ is first, and booking.py is
        # a module, so importing booking.site_calendar fails in this layout.
        subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, 'booking'); import booking; "
             "import menu_identity; import smart_live_test"],
            cwd=ROOT, check=True,
        )

    def test_next_month_end(self):
        for start, end in [(date(2026, 12, 1), date(2027, 1, 31)),
                           (date(2028, 1, 4), date(2028, 2, 29)),
                           (date(2027, 1, 4), date(2027, 2, 28))]:
            self.assertEqual(query_days(start)[-1], end)

    def test_release_at_16th_0800_jst(self):
        cases = (
            (datetime(2026, 12, 15, 23, 59, tzinfo=JST), date(2027, 1, 31)),
            (datetime(2026, 12, 16, 0, 0, tzinfo=JST), date(2027, 1, 31)),
            (datetime(2026, 12, 16, 7, 59, 59, tzinfo=JST), date(2027, 1, 31)),
            (datetime(2026, 12, 16, 8, 0, tzinfo=JST), date(2027, 2, 28)),
            (datetime(2026, 12, 31, 12, 0, tzinfo=JST), date(2027, 2, 28)),
            (datetime(2027, 1, 1, 8, 0, tzinfo=JST), date(2027, 2, 28)),
            (datetime(2027, 1, 16, 8, 0, tzinfo=JST), date(2027, 3, 31)),
            (datetime(2027, 12, 16, 8, 0, tzinfo=JST), date(2028, 2, 29)),
        )
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(query_end(now), expected)
                self.assertEqual(query_end(now.astimezone(timezone.utc)), expected)
                self.assertEqual(query_days(now)[-1], expected)
        self.assertEqual(query_end(date(2026, 12, 16)), date(2027, 1, 31))
        with self.assertRaises(ValueError):
            query_end(datetime(2026, 12, 16, 8, 0))

    def test_new_month_only_when_officially_offered(self):
        opening = datetime(2026, 12, 16, 8, 0, tzinfo=JST)
        before = opening - timedelta(seconds=1)
        self.assertTrue(all(d.month != 2 for d in monitor_plan(before, {12, 1, 2}, {}, set())))
        self.assertTrue(all(d.month != 2 for d in monitor_plan(opening, {12, 1}, {}, set())))
        # Simulate persisted December/January coverage before the new month opens.
        progress = {d.isoformat(): 1 for d in query_days(before)}
        near = {d for d in query_days(opening) if (d-opening.date()).days < 30}
        first = monitor_plan(opening, {12, 1, 2}, progress, set())
        progress.update({d.isoformat(): 2 for d in first})
        second = monitor_plan(opening, {12, 1, 2}, progress, set())
        self.assertTrue(near <= set(first) and near <= set(second))
        self.assertEqual(set(first), set(query_days(opening)))
        self.assertEqual(set(second), set(query_days(opening)))
        self.assertEqual(len(first), 69)
        self.assertEqual({d for d in first + second if d.month == 2},
                         {date(2027, 2, day) for day in range(1, 29)})
        self.assertFalse(any(year_end_closed(d) for d in first + second))

    def test_release_priority_resume_and_full_range(self):
        now = datetime(2026, 12, 16, 8, 0, tzinfo=JST)
        stamp = int(now.timestamp())
        months = {12, 1, 2}
        first = coverage_plan(now, months, {}, {}, set())
        feb = [date(2027, 2, i) for i in range(1, 29)]
        self.assertEqual(first[:28], feb)
        self.assertNotIn(feb[0], coverage_plan(now, {12, 1}, {}, {}, set()))
        attempted = {d.isoformat(): stamp for d in first[:10]}
        successes = {d.isoformat(): stamp for d in first[:9]}
        next_run = now + timedelta(minutes=15)
        second = coverage_plan(next_run, months, attempted, successes, {feb[9].isoformat()})
        self.assertEqual(second[:18], feb[10:])
        self.assertIn(feb[9], second)
        self.assertEqual(coverage_stats(next_run, months, successes)["new"], (9, 28))
        self.assertFalse(coverage_stats(now, {12, 1}, {})["offered"])
        self.assertEqual(release_stamp(datetime(2027, 1, 1, 8, tzinfo=JST)), stamp)
        complete = {d.isoformat(): stamp for d in query_days(now)}
        normal1 = coverage_plan(next_run, months, complete, complete, set())
        updated = dict(complete, **{d.isoformat(): stamp+900 for d in normal1})
        normal2 = coverage_plan(now+timedelta(minutes=30), months, updated, updated, set())
        self.assertEqual(set(normal1), set(query_days(now)))
        self.assertEqual(set(normal2), set(query_days(now)))
        self.assertEqual(len(normal1), 69)
        self.assertEqual(len(normal2), 69)
        self.assertEqual(coverage_stats(now+timedelta(minutes=16), months, complete)['far'][0], 0)

    def test_success_persistence_and_ambiguous_result(self):
        from save_monitor_state import merge_successes
        from monitor import Parser, monitor_result_status
        def status(message):
            page = Parser()
            page.feed("<p>空き検索結果</p><p>"+message+"</p>")
            return monitor_result_status(page)
        self.assertEqual(status("空き施設がないか、空き照会可能期間外です"), "ambiguous")
        self.assertEqual(status("該当する施設はありません"), "confirmed")
        self.assertEqual(status("異常"), "invalid")
        self.assertEqual(merge_successes({"a": 100, "old": 1},
                                        {"a": 90, "b": 120, "c": 130},
                                        {"a", "b"}, {"a", "b", "c"}),
                         {"a": 100, "b": 120})

    def test_budget_defers_unattempted_and_retains_ambiguous(self):
        import json, os, tempfile
        from unittest.mock import patch
        import monitor
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, 8, tzinfo=JST).astimezone(tz)
        t = int(datetime(2026, 12, 16, 8, tzinfo=JST).timestamp())
        calls = []
        def fake_fetch(opener, path, fields=None):
            if path == "sps04001":
                return '<form name="user"><input name="syumoku" value="024"></form><select name="month"><option value="12">12</option><option value="01">1</option><option value="02">2</option></select>'
            calls.append((fields["month"], fields["day"]))
            return "<p>空き検索結果</p><p>" + ("該当する施設はありません" if len(calls)==1 else "空き施設がないか、空き照会可能期間外です") + "</p>"
        original = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                old = {"old": {"date":"2027-02-01","area":"東区","venue":"東SC","time":"18:00-21:00"}}
                Path("seen.json").write_text(json.dumps(old))
                with patch("socket.socket", side_effect=AssertionError("network prohibited")), patch.object(monitor,"BrowserSession",side_effect=AssertionError("browser prohibited")), patch.object(monitor.dt, "datetime", Clock), patch.object(monitor.time,"time", return_value=t), patch.object(monitor.time,"monotonic",side_effect=lambda: monitor.SCAN_BUDGET_SECONDS+1 if len(calls)>=2 else 0), patch.object(monitor.time,"sleep"), patch.object(monitor,"fetch",side_effect=fake_fetch), patch.object(monitor,"send_discord",return_value=True), patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"test","PUBLIC_VACANCY_EXPORT":"NO","BOOKING_SHARED_TEST":"NO"}):
                    with self.assertRaisesRegex(RuntimeError, "Incomplete full-range scan"):
                        monitor.main()
                self.assertEqual(calls,[("12","16"),("02","01")])
                self.assertEqual(set(json.loads(Path("monitor_attempts_run.json").read_text())),{"2026-12-16","2027-02-01"})
                self.assertEqual(json.loads(Path("checked_dates_run.json").read_text()),["2026-12-16","2027-02-01"])
                self.assertEqual(set(json.loads(Path("monitor_responses_run.json").read_text())),
                                 {"2026-12-16","2027-02-01"})
                self.assertEqual(json.loads(Path("failed_dates.json").read_text()),[])
                self.assertEqual(json.loads(Path("seen.json").read_text()),old)
                health=json.loads(Path("monitor_channel_health_run.json").read_text())
                self.assertEqual(health["removal_rechecks"],{"2027-02-01":"deferred"})
                self.assertEqual(health["pending_removal_dates"],["2027-02-01"])
            finally:
                os.chdir(original)

    def test_public_rows_need_complete_visible_evidence(self):
        from monitor import Parser, monitor_result_status, parse_results
        day = date(2027, 2, 8)
        row = "<p>No.</p><p>施設</p><p>東SC第1競技場</p><p>地域</p><p>東区</p><p>供用区分</p><p>18:00–21:00</p>"
        def page(body):
            result = Parser()
            result.feed("<p>空き検索結果</p>"+body)
            return result
        complete = page(row+'<input type="hidden" name="ymd" value="20270208"><input type="hidden" name="sy_cd" value="024">')
        self.assertEqual(monitor_result_status(complete, day), "confirmed")
        self.assertEqual(parse_results(complete.text, day)[0]["time"], "18:00-21:00")
        self.assertEqual(monitor_result_status(complete, date(2027, 2, 9)), "invalid")
        self.assertEqual(monitor_result_status(page(row.replace("18:00–21:00","18:99–21:00")),day), "invalid")
        self.assertEqual(monitor_result_status(page("<p>No.</p><p>施設</p><p>中SC</p>"+row),day), "invalid")
        self.assertEqual(monitor_result_status(page(row+'<input type="hidden" name="sy_cd" value="023">'),day), "invalid")
        self.assertEqual(parse_results(page(row.replace("18:00–21:00","09:00–12:00")).text, day), [])

    def test_double_channel_failure_defers_without_false_attempts(self):
        import json, os, tempfile, urllib.error
        from unittest.mock import patch, MagicMock
        import monitor
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, 8, tzinfo=JST).astimezone(tz)
        t = int(Clock.now(JST).timestamp())
        calls = []
        home_calls = []
        def fake_fetch(opener, path, fields=None):
            if path == "https://www.net.city.nagoya.jp/sporec/index.html":
                home_calls.append(path)
                return "<html>home</html>"
            if path == "sps04001":
                return '<form name="user"><input name="syumoku" value="024"></form><select name="month"><option value="12">12</option><option value="01">1</option><option value="02">2</option></select>'
            calls.append((fields["month"],fields["day"]))
            raise urllib.error.URLError(TimeoutError())
        browser = MagicMock()
        browser.query.side_effect = TimeoutError("simulated")
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                with patch("socket.socket",side_effect=AssertionError("network prohibited")), patch.object(monitor,"BrowserSession",return_value=browser), patch.object(monitor.dt,"datetime",Clock), patch.object(monitor.time,"time",return_value=t), patch.object(monitor.time,"monotonic",return_value=100), patch.object(monitor.time,"sleep"), patch.object(monitor,"fetch",side_effect=fake_fetch), patch.object(monitor,"send_discord",return_value=True), patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"test","PUBLIC_VACANCY_EXPORT":"NO","BOOKING_SHARED_TEST":"NO"}):
                    with self.assertRaisesRegex(RuntimeError,"No confirmed"):
                        monitor.main()
                self.assertEqual(calls,[("12","16"),("02","01")])
                self.assertEqual(browser.query.call_count,2)
                self.assertTrue(home_calls)
                self.assertEqual(set(json.loads(Path("monitor_attempts_run.json").read_text())),{"2026-12-16","2027-02-01"})
                self.assertEqual(json.loads(Path("monitor_responses_run.json").read_text()),{})
                self.assertEqual(json.loads(Path("checked_dates_run.json").read_text()),[])
            finally:
                os.chdir(previous)

    def test_circuit_half_open_resumes_scan(self):
        import json, os, tempfile, urllib.error
        from unittest.mock import patch, MagicMock
        import monitor
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 16, 8, tzinfo=JST).astimezone(tz)
        t = int(Clock.now(JST).timestamp())
        clock = [100.0]
        dates = [date(2027,2,i) for i in (1,2,3,4)]
        calls = []
        home_calls = []
        def fake_fetch(opener,path,fields=None):
            if path == "https://www.net.city.nagoya.jp/sporec/index.html":
                home_calls.append(path)
                return "<html>home</html>"
            if path == "sps04001":
                return '<form name="user"><input name="syumoku" value="024"></form><select name="month"><option value="02">2</option></select>'
            calls.append(fields["day"])
            if len(calls)<=2:
                raise urllib.error.URLError(TimeoutError())
            return "<p>空き検索結果</p><p>該当する施設はありません</p>"
        browser = MagicMock()
        browser.query.side_effect = TimeoutError("simulated")
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                with patch("socket.socket",side_effect=AssertionError("network prohibited")), patch.object(monitor,"BrowserSession",return_value=browser), patch.object(monitor.dt,"datetime",Clock), patch.object(monitor.time,"time",side_effect=lambda:t+clock[0]-100), patch.object(monitor.time,"monotonic",side_effect=lambda:clock[0]), patch.object(monitor.time,"sleep",side_effect=lambda delay:clock.__setitem__(0,clock[0]+delay)), patch.object(monitor,"coverage_plan",return_value=dates), patch.object(monitor,"fetch",side_effect=fake_fetch), patch.object(monitor,"send_discord",return_value=True), patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"test","PUBLIC_VACANCY_EXPORT":"NO","BOOKING_SHARED_TEST":"NO"}):
                    monitor.main()
                self.assertEqual(calls, ["01","02","03","04","01","02"])
                self.assertEqual(browser.query.call_count,2)
                self.assertTrue(home_calls)
                self.assertGreaterEqual(clock[0],100 + monitor.channel_cooldown(2))
                self.assertLess(clock[0],140)
                self.assertEqual([monitor.channel_cooldown(n) for n in (2,3,4,5)], [30,60,120,120])
                self.assertEqual(set(json.loads(Path("checked_dates_run.json").read_text())), {d.isoformat() for d in dates})
                self.assertEqual(json.loads(Path("failed_dates.json").read_text()),[])
            finally:
                os.chdir(previous)

    def test_direct_browser_entry_prefers_public_search(self):
        from browser_fallback import BrowserSession, SEARCH, HOME
        from unittest.mock import MagicMock
        browser = BrowserSession.__new__(BrowserSession)
        browser.home_first = False
        page = MagicMock()
        browser.search_page(page, lambda ms: ms)
        self.assertEqual(page.goto.call_count, 1)
        self.assertEqual(page.goto.call_args.args[0], SEARCH)
        page.get_by_role.assert_not_called()
        page.reset_mock()
        page.goto.side_effect = [TimeoutError("direct"),None]
        page.get_by_role.return_value.count.return_value = 1
        browser.search_page(page,lambda ms: ms)
        self.assertEqual([c.args[0] for c in page.goto.call_args_list], [SEARCH,HOME])
        page.reset_mock()
        page.goto.side_effect = None
        page.goto.return_value.status = 200
        browser.home_first = True
        browser.search_page(page,lambda ms: ms)
        self.assertEqual([c.args[0] for c in page.goto.call_args_list], [HOME])
        self.assertFalse(browser.home_first)
        browser.home_first = True
        page.goto.return_value.status = 503
        with self.assertRaisesRegex(RuntimeError, "Public homepage HTTP 503"):
            browser.search_page(page, lambda ms: ms)

    def test_desktop_public_request_guard(self):
        from monitor_desktop import ENTRY, RESULT, FILTER_KEYS, RESULT_KEYS, request_allowed
        from urllib.parse import urlencode
        day=date(2027,2,8)
        def allowed(phase, url, fields, **changes):
            values = dict(method="POST",url=url,navigation=True,content_type="application/x-www-form-urlencoded",
                          body=urlencode(fields).encode(),selected="1401",day=day)
            values.update(changes)
            return request_allowed(phase,**values)
        self.assertTrue(allowed("entry",ENTRY,{},method="GET"))
        f=dict.fromkeys(FILTER_KEYS,"")
        f.update(syorikbn="05",syumoku="024",shselect="2",smselect="3")
        self.assertTrue(allowed("filter",ENTRY,f))
        r=dict.fromkeys(RESULT_KEYS,"")
        r.update(sisetu="1401",syumoku="024",month="02",day="08",rimon="02",riday="08",time="1",sub0="0")
        self.assertTrue(allowed("result",RESULT,r))
        self.assertFalse(allowed("result",RESULT,dict(r,sisetu="0261")))
        self.assertFalse(allowed("result",RESULT,dict(r,day="09")))
        self.assertFalse(allowed("result",RESULT,dict(r,syumoku="023")))
        self.assertFalse(allowed("result",RESULT.replace("05002","05003"),r))
        self.assertFalse(allowed("done",RESULT,r))
        self.assertFalse(allowed("result",RESULT,r,navigation=False))
        self.assertFalse(allowed("result",RESULT,r,body=urlencode(r).encode()+b"&syumoku=024"))

    def test_desktop_partial_evidence_is_not_city_coverage(self):
        from monitor_desktop import summarize, plan, merge_state, report, TARGETS
        d="2026-12-22"
        good={"sisetu":"1401","rimd":"20261222","syumoku":"024","kyocd":"05"}
        cells={(d,"18:00-21:00"):{"status":"AVAILABLE","count":3,"public_identities":[good]},
               (d,"09:00-12:00"):{"status":"AVAILABLE","count":1,"public_identities":[]},
               (d,"12:00-15:00"):{"status":"NO_VACANCY","count":0},
               (d,"15:00-18:00"):{"status":"UNPUBLISHED","count":None},
               ("2026-12-23","18:00-21:00"):{"status":"AVAILABLE","count":2,"public_identities":[good]}}
        summary=summarize(cells,"1401",{d,"2026-12-23"})
        self.assertEqual(set(summary),{d})
        self.assertEqual(summary[d]["18:00-21:00"]["count"],3)
        self.assertNotIn("09:00-12:00",summary[d])
        self.assertEqual(summary[d]["15:00-18:00"]["status"],"UNPUBLISHED")
        self.assertIn("非全市确认",report({"venue":"東SC第1競技場","state":"EVIDENCE","dates":summary}))
        now=20000
        old={"東SC第1競技場":{"at":now-100,"state":"QUERY_FAILED"}}
        previous={"old":{"date":d,"venue":"東SC第1競技場"}}
        venue,start,window=plan({d},previous,old,date(2026,12,16),now)
        self.assertNotEqual(venue,"東SC第1競技場")
        self.assertEqual(start,date.fromisoformat(d))
        self.assertEqual(window,{d})
        self.assertIsNone(plan({d},previous,{v:{"at":now} for v in TARGETS},date(2026,12,16),now))
        self.assertEqual(merge_state(old,{"東SC第1競技場":{"at":now-200}},now),old)
        self.assertEqual(merge_state(old,{},now+172801),{})
        self.assertIsNotNone(plan({"2026-12-17"},previous,{},date(2026,12,16),now))
        self.assertIsNone(plan({"2026-12-15"},previous,{},date(2026,12,16),now))

    def test_desktop_probe_integration_never_erases_ambiguous_date(self):
        import json, os, tempfile
        from unittest.mock import patch
        import monitor, monitor_desktop
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):
                return cls(2026,12,16,8,tzinfo=JST).astimezone(tz)
        t=int(Clock.now(JST).timestamp())
        d="2027-02-08"; confirmed="2027-02-09"
        dates=[date.fromisoformat(d),date.fromisoformat(confirmed)]
        def fake_fetch(opener,path,fields=None):
            if path=="sps04001":
                return '<form name="user"><input name="syumoku" value="024"></form><select name="month"><option value="02">2</option></select>'
            return "<p>空き検索結果</p><p>"+("該当する施設はありません" if fields["day"]=="09" else "空き施設がないか、空き照会可能期間外です")+"</p>"
        desktop={"venue":"東SC第1競技場","state":"EVIDENCE","at":t,"dates":{d:{"18:00-21:00":{"status":"AVAILABLE","count":3}}}}
        previous=os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                old={"old":{"date":d,"venue":"東SC第1競技場","area":"東区","time":"18:00-21:00"}}
                Path("seen.json").write_text(json.dumps(old))
                with patch("socket.socket",side_effect=AssertionError("network prohibited")), patch.object(monitor.dt,"datetime",Clock), patch.object(monitor.time,"time",return_value=t), patch.object(monitor.time,"monotonic",return_value=100), patch.object(monitor.time,"sleep"), patch.object(monitor,"coverage_plan",return_value=dates), patch.object(monitor,"fetch",side_effect=fake_fetch), patch.object(monitor_desktop,"run",return_value=desktop) as probe, patch.object(monitor,"send_discord",return_value=True) as notify, patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"test","PUBLIC_VACANCY_EXPORT":"NO","PUBLIC_DESKTOP_MONITOR":"YES","BOOKING_SHARED_TEST":"NO"}):
                    monitor.main()
                self.assertEqual(probe.call_count,1)
                self.assertEqual(probe.call_args.kwargs["priority"],{("東SC第1競技場",d):0})
                self.assertEqual(json.loads(Path("checked_dates_run.json").read_text()),[d,confirmed])
                self.assertEqual(json.loads(Path("failed_dates.json").read_text()),[])
                self.assertEqual(json.loads(Path("seen.json").read_text()),old)
                body = notify.call_args.args[0]["embeds"][0]["description"]
                self.assertIn("消失待复核",body)
                self.assertIn("東SC第1競技場 · 3面",body)
                self.assertNotIn("已消失 ·",body)
            finally:
                os.chdir(previous)

    def test_desktop_calendar_merges_individual_slots_and_expiry(self):
        from monitor_desktop import merge_state, cache_stats, plan, TARGETS
        d="2026-12-22"; next_day="2026-12-23"; venue="東SC第1競技場"; now=20000
        zero={"status":"NO_VACANCY","count":0}
        available={"status":"AVAILABLE","count":2}
        first={venue:{"at":now-100,"start":d,"state":"EVIDENCE","dates":{d:{"18:00-21:00":available,"09:00-12:00":zero}}}}
        second={venue:{"at":now,"start":next_day,"state":"EVIDENCE","dates":{d:{"18:00-21:00":zero},next_day:{"18:00-21:00":zero}}}}
        merged=merge_state(first,second,now)
        calendar=merged[venue]["calendar"]
        self.assertEqual(calendar[d]["18:00-21:00"],dict(zero,at=now))
        self.assertEqual(calendar[d]["09:00-12:00"],dict(zero,at=now-100))
        self.assertEqual(calendar[next_day]["18:00-21:00"],dict(zero,at=now))
        failed=merge_state(merged,{venue:{"at":now+1,"state":"QUERY_FAILED","dates":{}}},now+1)
        self.assertEqual(failed[venue]["calendar"],calendar)
        self.assertEqual(failed[venue]["state"],"QUERY_FAILED")
        self.assertEqual(cache_stats({d,next_day},failed,date(2026,12,16),now+1),{"slots":2,"venue_days":2})
        self.assertEqual(cache_stats({d,next_day},failed,date(2026,12,16),now+1801),{"slots":0,"venue_days":0})
        all_cached={v:{"at":now-1800,"calendar":{d:{"18:00-21:00":dict(zero,at=now-10)}}} for v in TARGETS}
        self.assertIsNone(plan({d},{},all_cached,date(2026,12,16),now))
        self.assertIsNotNone(plan({d},{},all_cached,date(2026,12,16),now+1801))
        self.assertEqual(merge_state(failed,{},now+172802),{})

    def test_desktop_cache_stores_complete_approved_window(self):
        import json, tempfile
        from unittest.mock import patch
        import monitor_desktop as desktop
        d="2026-12-22"; extra="2026-12-23"; excluded="2026-12-29"; beyond="2027-01-20"
        venue="東SC第1競技場"; selected="1401"
        cells={}
        for day in (d,extra,excluded,beyond):
            cells[(day,"18:00-21:00")]={"status":"NO_VACANCY","count":0}
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/"state.json"; run=Path(tmp)/"run.json"
            with patch.object(desktop,"STATE",state),patch.object(desktop,"RUN_STATE",run),patch.object(desktop,"query_calendar",return_value=(selected,cells)) as query,patch.object(desktop.time,"time",return_value=20000),patch.object(desktop.time,"monotonic",return_value=100):
                result=desktop.run({d},{},date(2026,12,16),130,allowed_days={d,extra,beyond})
            self.assertEqual(query.call_count,3)
            self.assertEqual(len(result['probes']),3)
            self.assertEqual(len({p['venue'] for p in result['probes']}),3)
            self.assertEqual(result["cached_dates"],2)
            self.assertEqual(set(result["dates"]),{d})
            persisted=json.loads(run.read_text())
            self.assertEqual(len(persisted),3)
            for info in persisted.values():
                self.assertEqual(set(info["dates"]),{d,extra})
            self.assertNotIn(excluded,persisted[venue]["dates"])
            self.assertNotIn(beyond,persisted[venue]["dates"])

    def test_monitor_explicit_range_and_ambiguous_identity(self):
        from monitor import Parser, monitor_result_status
        d=date(2027,2,8)
        def status(body):
            page=Parser()
            page.feed("<p>空き検索結果</p>"+body)
            return monitor_result_status(page,d)
        self.assertEqual(status("<p>空き施設がないか、</p><span>空き照会可能期間外です</span>"),"ambiguous")
        self.assertEqual(status("<p>空き照会可能期間外です。</p>"),"outside_range")
        self.assertEqual(status('<p>空き施設がないか、空き照会可能期間外です</p><input type="hidden" name="ymd" value="20270209">'),"invalid")
        self.assertEqual(status('<p>空き施設がないか、空き照会可能期間外です</p><input type="hidden" name="sy_cd" value="023">'),"invalid")

    def test_diagnostic_sources_partition_without_inflating_confirmation(self):
        from monitor_evidence import classify,counts,merge_state,wide_due
        now=20000; today=date(2027,2,1)
        d1,d2,d3,d4,d5,d6,d7,d8,d9=("2027-02-%02d"%d for d in range(8,17))
        venue="東SC第1競技場"
        zero={"status":"NO_VACANCY","count":0}
        marker={"status":"UNPUBLISHED","count":None}
        positive={"status":"AVAILABLE","count":2}
        at={d:now for d in (d1,d2,d3,d4,d5,d6,d7,d8,d9)}
        responded={d:now for d in at if d!=d9}
        verified={d1,d2}
        desk_state={venue:{"at":now-100,"calendar":{d5:{"18:00-21:00":dict(marker,at=now-100)},d6:{"18:00-21:00":dict(zero,at=now-1900)},d7:{"18:00-21:00":dict(positive,at=now-100)}}}}
        current={"venue":venue,"at":now,"state":"EVIDENCE","dates":{d4:{"18:00-21:00":zero},d8:{"18:00-21:00":positive}}}
        evidence=classify(at,responded,verified,{"row":{"date":d1}}, {d3,d4,d5,d6,d7,d8},{},{d3:now},{d3:now},desk_state,current,today,now)
        self.assertEqual(evidence[d1]["reason"],"confirmed_matching")
        self.assertEqual(evidence[d2]["reason"],"confirmed_empty")
        self.assertEqual(evidence[d3]["reason"],"mobile_date_open")
        self.assertEqual((evidence[d4]["reason"],evidence[d4]["source"]),("desktop_zero","desktop_current"))
        self.assertEqual((evidence[d5]["reason"],evidence[d5]["source"]),("desktop_unpublished","desktop_cache"))
        self.assertEqual(evidence[d6]["reason"],"ambiguous_unknown")
        self.assertEqual((evidence[d7]["reason"],evidence[d7]["source"]),("desktop_available","desktop_cache"))
        self.assertEqual((evidence[d8]["reason"],evidence[d8]["source"]),("desktop_available","desktop_current"))
        self.assertEqual(evidence[d9]["reason"],"transport")
        self.assertEqual(sum(counts(evidence).values()),len(at))
        self.assertEqual(verified,{d1,d2})
        self.assertFalse(wide_due(d3,evidence,now+1799))
        self.assertTrue(wide_due(d3,evidence,now+1800))
        new={d3:{"at":now+60,"evidence_at":now+60,"reason":"ambiguous_unknown","source":"mobile"}}
        merged=merge_state(evidence,new,set(at),now+60)
        self.assertEqual(merged[d3]["reason"],"ambiguous_unknown")
        self.assertEqual(merged[d3]["wide_probe_at"],now)
        self.assertEqual(merge_state(merged,evidence,set(at),now+60)[d3],merged[d3])

    def test_wide_explicit_empty_confirms_but_daytime_only_does_not(self):
        import json, os, tempfile
        from unittest.mock import patch
        import monitor
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):
                return cls(2026,12,16,8,tzinfo=JST).astimezone(tz)
        t=int(Clock.now(JST).timestamp())
        dates=[date(2027,2,d) for d in (8,9,10,11)]
        def fake_fetch(opener,path,fields=None):
            if path=="sps04001":
                return '<form name="user"><input name="syumoku" value="024"></form><select name="month"><option value="02">2</option></select>'
            day=fields["day"]
            if day=="11" or (day=="08" and fields["kyoyo1"]=="07"):
                body="<p>該当する施設はありません</p>"
            elif day=="10":
                body="<p>空き照会可能期間外です</p>"
            elif day=="09" and fields["kyoyo1"]=="07":
                body='<p>No.</p><p>施設</p><p>東SC第1競技場</p><p>地域</p><p>東区</p><p>供用区分</p><p>09:00–12:00</p><input type="hidden" name="ymd" value="20270209"><input type="hidden" name="sy_cd" value="024">'
            else:
                body="<p>空き施設がないか、空き照会可能期間外です</p>"
            return "<p>空き検索結果</p>"+body
        previous=os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                old={"empty":{"date":"2027-02-08","venue":"東SC","area":"東区","time":"18:00-21:00"},
                     "daytime":{"date":"2027-02-09","venue":"東SC","area":"東区","time":"18:00-21:00"},
                     "outside":{"date":"2027-02-10","venue":"東SC","area":"東区","time":"18:00-21:00"}}
                Path("seen.json").write_text(json.dumps(old))
                with patch("socket.socket",side_effect=AssertionError("network prohibited")),patch.object(monitor.dt,"datetime",Clock),patch.object(monitor.time,"time",return_value=t),patch.object(monitor.time,"monotonic",return_value=100),patch.object(monitor.time,"sleep"),patch.object(monitor,"coverage_plan",return_value=dates),patch.object(monitor,"fetch",side_effect=fake_fetch),patch.object(monitor,"send_discord",return_value=True),patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"test","PUBLIC_VACANCY_EXPORT":"NO","PUBLIC_DESKTOP_MONITOR":"NO","BOOKING_SHARED_TEST":"NO"}):
                    monitor.main()
                evidence=json.loads(Path("monitor_date_evidence_run.json").read_text())
                self.assertEqual(evidence["2027-02-08"]["reason"],"confirmed_empty")
                self.assertEqual(evidence["2027-02-09"]["reason"],"confirmed_empty")
                self.assertEqual(evidence["2027-02-10"]["reason"],"outside_range")
                self.assertEqual(json.loads(Path("checked_dates_run.json").read_text()),["2027-02-08","2027-02-09","2027-02-11"])
                self.assertEqual(json.loads(Path("seen.json").read_text()),{k:v for k,v in old.items() if k=="outside"})
            finally:
                os.chdir(previous)

    def test_annual_shutdown(self):
        for year in (2026, 2027, 2028):
            last_open = date(year, 12, 28)
            self.assertFalse(year_end_closed(last_open))
            self.assertFalse(year_end_closed(last_open + timedelta(days=7)))
            for offset in range(1, 7):
                closed = last_open + timedelta(days=offset)
                self.assertTrue(year_end_closed(closed))
                self.assertNotIn(closed, query_days(last_open))

    def test_month_not_offered_and_every_run_full_range(self):
        today = date(2026, 12, 5)
        self.assertTrue(all(d.month == 12 for d in monitor_plan(today, {12}, {}, set())))
        progress = {}
        for stamp in (1, 2):
            batch = monitor_plan(today, {12, 1}, progress, set())
            self.assertEqual(len(batch), 52)
            self.assertEqual(len(set(batch)), len(batch))
            self.assertEqual(set(batch), set(query_days(today)))
            progress.update({d.isoformat(): stamp for d in batch})

    def test_missed_scan_prioritizes_untouched_dates_without_omitting_any(self):
        today = date(2027, 3, 1)
        available = query_days(today)
        first = monitor_plan(today, {3, 4}, {}, {available[-1].isoformat()})
        self.assertEqual(first[0], available[-1])
        progress = {d.isoformat(): 100 for d in first[:35]}
        second = monitor_plan(today, {3, 4}, progress, set())
        self.assertEqual(set(second[:len(available)-35]), set(first[35:]))
        self.assertEqual(set(first), set(available))
        self.assertEqual(set(second), set(available))

    def test_two_full_monitor_runs_include_every_offered_date(self):
        import json, os, tempfile
        from unittest.mock import patch
        import monitor
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):
                return cls(2026,12,16,10,tzinfo=JST).astimezone(tz)
        stamp=int(Clock.now(JST).timestamp())
        days=query_days(Clock.now(JST))
        expected={(d.strftime("%m"), d.strftime("%d")) for d in days}
        calls=[]
        def fake_fetch(opener,path,fields=None):
            if path=="sps04001":
                return '<form name="user"><input name="syumoku" value="024"></form><select name="month"><option value="12">12</option><option value="01">1</option><option value="02">2</option></select>'
            calls.append((fields["month"],fields["day"]))
            return "<p>空き検索結果</p><p>該当する施設はありません</p>"
        previous=os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                with patch("socket.socket",side_effect=AssertionError("network prohibited")), patch.object(monitor,"BrowserSession",side_effect=AssertionError("browser prohibited")), patch.object(monitor.dt,"datetime",Clock), patch.object(monitor.time,"time",return_value=stamp), patch.object(monitor.time,"monotonic",return_value=100), patch.object(monitor.time,"sleep"), patch.object(monitor,"fetch",side_effect=fake_fetch), patch.object(monitor,"send_discord",return_value=True) as notify, patch.dict(os.environ,{"DISCORD_WEBHOOK_URL":"test","PUBLIC_VACANCY_EXPORT":"NO","PUBLIC_DESKTOP_MONITOR":"NO","BOOKING_SHARED_TEST":"NO"}):
                    for _ in range(2):
                        calls.clear()
                        monitor.main()
                        self.assertEqual(len(calls),69)
                        self.assertEqual(set(calls),expected)
                        current=json.loads(Path("monitor_attempts_run.json").read_text())
                        responses=json.loads(Path("monitor_responses_run.json").read_text())
                        confirmed=json.loads(Path("checked_dates_run.json").read_text())
                        monthly=monthly_run_stats(days,current,responses,confirmed)
                        self.assertEqual([r["planned"] for r in monthly.values()],[13,28,28])
                        self.assertTrue(all(len(set(r.values()))==1 for r in monthly.values()))
                        msg = notify.call_args_list[-1].args[0]
                        self.assertEqual(len(msg["embeds"]),1)
                        embed=msg["embeds"][0]
                        self.assertIn("查询 69/69天",embed["footer"]["text"])
                        for month in ("2026年12月","2027年1月","2027年2月"):
                            self.assertIn(month,embed["description"])
                        self.assertEqual(embed["description"].count("暂无匹配空场"),3)
                        # Fresh cached coverage does not waive the next scan.
                        Path("monitor_date_progress.json").write_text(json.dumps(current))
                        Path("monitor_date_success.json").write_text(json.dumps(current))
            finally:
                os.chdir(previous)

    def test_compact_monthly_discord_partition_and_pagination(self):
        from monitor import build_monthly_reports
        now=datetime(2026,12,16,10,tzinfo=JST)
        monthly={month:{"planned":n,"attempted":n,"responded":n,"confirmed":n}
                 for month,n in (("2026-12",13),("2027-01",28),("2027-02",28))}
        monthly["2027-02"]["confirmed"]=0
        found={"dec":{"date":"2026-12-22","area":"東区","venue":"東SC第1競技場","time":"18:00-21:00"},
               "jan":{"date":"2027-01-07","area":"天白区","venue":"天白SC第2競技場","time":"18:00-21:00"}}
        for n in range(130):
            found[f"extra{n}"]={"date":"2027-01-09","area":"昭和区","venue":f"测试场馆{n:03d}号",
                                 "time":"09:00-12:00"}
        # Desktop supplemental positive belongs to February, never counted as
        # a confirmed mobile match.
        desktop={"state":"EVIDENCE","venue":"東SC第1競技場","dates":{
            "2027-02-08":{"18:00-21:00":{"status":"AVAILABLE","count":3}}}}
        diagnostics={"2027-02-08":{"reason":"desktop_available","source":"desktop_current"}}
        reports=build_monthly_reports(monthly,found,{"dec":found["dec"]},{},diagnostics,desktop,
                                     now,date(2027,2,28),190,6,0,"12345")
        self.assertEqual(len(reports),1)
        msg=reports[0]
        self.assertEqual(msg["allowed_mentions"],{"users":["12345"]})
        self.assertEqual(len(msg["embeds"]),1)
        embed=msg["embeds"][0]
        self.assertIn("查询 69/69天",embed["footer"]["text"])
        for month in ("2026年12月","2027年1月","2027年2月"):
            self.assertIn(month,embed["description"])
        full=msg.get("_full_report",embed["description"])
        december=full.split("2026年12月",1)[1].split("2027年1月",1)[0]
        january=full.split("2027年1月",1)[1].split("2027年2月",1)[0]
        february=full.split("2027年2月",1)[1]
        self.assertIn("12/22（星期二）",december)
        self.assertIn("🆕 ⭐️ 東区 · 東SC第1競技場",december)
        self.assertNotIn("01/07",december)
        self.assertNotIn("02/08",december)
        self.assertIn("01/07（星期四）",january)
        self.assertNotIn("12/22",january)
        self.assertNotIn("02/08",january)
        self.assertIn("空场 0 条",february)
        self.assertIn("本月没有已确认结果",february)
        self.assertIn("电脑版独立空场（非全区确认）",february)
        self.assertIn("02/08（星期一）",february)
        self.assertLessEqual(len(embed["description"].encode("utf-16-le"))//2,4096)
        for n in range(130):
            self.assertEqual(january.count(f"测试场馆{n:03d}号"),1)

    def test_page_integrity_and_visible_single_scope(self):
        import monitor
        day = date(2027, 2, 11)
        header = "バドミントン 全地域 希望日：2月11日 供用区分１：全供用 供用区分２：－－"
        row = "<p>No.</p><p>施設</p><p>天白SC第2競技場</p><p>地域</p><p>天白区</p>" \
              "<p>月日</p><p>2月11日</p><p>供用区分</p><p>09:00-12:00</p>"
        def page(title=header, body=row):
            p = monitor.Parser()
            p.feed("<p>空き検索結果</p><p>"+title+"</p>"+body)
            return p
        def status(p):
            return monitor.monitor_result_status(p, day, whole=True)
        self.assertEqual(status(page()), "confirmed")
        for value in ("<a>次へ</a>", '<input type="submit" value="次のページ">',
                      "<p>全2件</p>", '<a rel="next"></a>'):
            self.assertEqual(status(page(body=row+value)), "incomplete")
        self.assertEqual(status(page(body=row+'<input disabled value="次へ">')), "confirmed")
        self.assertEqual(status(page(body=row.replace("11日", "12日"))), "invalid")
        for invalid in (header.replace("11日","12日"), header.replace("全地域","東区"),
                        header.replace("全供用","夜間"), header.replace("11日","11日とその翌日")):
            self.assertEqual(status(page(invalid)), "invalid")
        with self.assertRaisesRegex(ValueError, "Partial pair"):
            monitor.parse_pair_results(page(header.replace("11日","11日とその翌日"),row+"次へ"),
                                       day,day+timedelta(days=1),whole=True)

    def test_pair_identity_requires_same_date_and_visible_slot(self):
        from monitor import identity_rows
        first, second = "2026-12-23", "2026-12-24"
        venue, area, slot = "天白SC第2競技場", "天白区", "18:00-21:00"
        row = (second, venue, "0702", "05", slot, venue, area)
        def extract(page, html, day):
            return [row, row[:4]+("09:00-12:00",)+row[5:], row[:6]+("東区",)]
        visible = {second:[dict(venue=venue, area=area, time=slot)]}
        self.assertEqual(identity_rows(None, {first:"a", second:"a"}, visible, extract), [row])

    def test_live_slot_ends_and_jst_midnight(self):
        from monitor import slot_active
        t = datetime(2026,12,18,12,tzinfo=timezone.utc)
        self.assertFalse(slot_active("2026-12-18", "18:00-21:00", t))
        self.assertTrue(slot_active("2026-12-18", "18:00-21:00", t-timedelta(seconds=1)))
        self.assertTrue(slot_active("2026-12-19", "09:00-12:00", t))
        self.assertTrue(slot_active("2026-12-18", "21:00-24:00", t))
        self.assertFalse(slot_active("2026-12-18", "21:00-24:00", t+timedelta(hours=3)))

    def test_partial_run_deferred_priority_and_discord(self):
        import contextlib, json, os, tempfile
        from unittest.mock import patch
        import monitor
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026,12,18,21,45,tzinfo=JST).astimezone(tz)
        stamp = int(Clock.now(JST).timestamp())
        days = [date(2027,2,i) for i in range(1,5)]
        calls = []
        def fetch(opener, path, fields=None):
            if path == "sps04001":
                return ('<form name="user"><input name="syumoku" value="024">'
                        '<input type="radio" name="joken" value="1">'
                        '<input type="radio" name="joken" value="2"></form>'
                        '<select name="month"><option value="02">2</option></select>')
            calls.append((fields["day"], fields["joken"]))
            body = "<p>該当する施設はありません</p>"
            if fields["day"] == "02":
                body += '<input value="次へ">'
            return "<p>空き検索結果</p>"+body
        old = {str(k):dict(date=f"2027-02-0{k}",area="天白区",venue=f"会場{k}",
                           time="18:00-21:00") for k in (2,3)}
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp), contextlib.ExitStack() as stack:
            Path("seen.json").write_text(json.dumps(old))
            Path("failed_dates.json").write_text('["2027-02-02"]')
            Path("monitor_channel_health.json").write_text(json.dumps({
                "timestamp":stamp-955, "deferred_dates":["2027-02-04"]}))
            stack.enter_context(patch.dict(os.environ, {"PUBLIC_VACANCY_EXPORT":"NO",
                "PUBLIC_DESKTOP_MONITOR":"NO", "DISCORD_WEBHOOK_URL":"test",
                "BOOKING_SHARED_TEST":"NO", "GITHUB_RUN_ID":"1234","GITHUB_RUN_ATTEMPT":"1",
                "GITHUB_STEP_SUMMARY":""}))
            stack.enter_context(patch("socket.socket",side_effect=AssertionError("offline")))
            stack.enter_context(patch.object(monitor.dt,"datetime",Clock))
            stack.enter_context(patch.object(monitor.time,"time",return_value=stamp))
            stack.enter_context(patch.object(monitor.time,"sleep"))
            stack.enter_context(patch.object(monitor,"coverage_plan",return_value=days))
            stack.enter_context(patch.object(monitor,"fetch",side_effect=fetch))
            notify = stack.enter_context(patch.object(monitor,"send_discord",return_value=True))
            monitor.main()
            self.assertEqual(set(calls[:2]), {("02","1"),("04","1")})
            self.assertEqual(len(calls),5)
            self.assertEqual(calls[-1],("03","1"))
            self.assertEqual(len(set(calls[:-1])),4)
            self.assertEqual(json.loads(Path("seen.json").read_text()), {"2":old["2"]})
            health = json.loads(Path("monitor_channel_health_run.json").read_text())
            self.assertEqual(health["run_id"],"1234")
            self.assertEqual(health["retry_dates"],["2027-02-02"])
            self.assertEqual(health["partial_dates"],health["retry_dates"])
            self.assertEqual(health["confirmed"],3)
            self.assertEqual(notify.call_count,1)
            msg = notify.call_args.args[0]
            self.assertIn("确认 3/4",msg["content"])
            self.assertIn("距上轮 15分55秒",msg["embeds"][0]["footer"]["text"])
            report = msg["embeds"][0]["description"]
            self.assertIn("结果不完整 · 02 日",report)
            self.assertIn("已消失 · 02-03",report)
            self.assertNotIn("已消失 · 02-02",report)

    def test_end_of_month_window_shrinks(self):
        today = date(2027, 1, 31)
        batch = monitor_plan(today, {1, 2}, {}, set())
        self.assertEqual(batch, [d for d in query_days(today) if d.month in {1, 2}])
        self.assertEqual(len(batch), 29)
        self.assertEqual(query_end(today), date(2027, 3, 31))


if __name__ == "__main__":
    unittest.main()
