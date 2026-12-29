import unittest,os,json,time
from pathlib import Path
from datetime import datetime
from unittest.mock import patch
import scheduled_booking as a


class ScheduledTests(unittest.TestCase):
    def setUp(self):
        self.cfg=json.loads(Path(__file__).with_name("config.json").read_text())
        self.cfg["scheduled_booking_enabled"]=True
        self.key=("2027-01-11","昭和SC第1競技場","09:00-12:00")
        self.row=dict(zip(("date","venue","time"),self.key),area="昭和区")
        def mock(name,**kwargs):
            p=patch.object(a,name,**kwargs)
            self.addCleanup(p.stop)
            return p.start()
        self.guard=mock("transport",return_value={"phase":"EMPTY","accepted":False})
        self.api=mock("single_booking",return_value=("VERIFIED_ONE",4))
        self.history=mock("read_history",return_value=({},set()))
        self.discord=mock("send_discord",return_value="123")
        mock("read_public_rows",return_value=[(*self.key[:2],"9999","01",self.key[2],self.key[1],"昭和区")])

    def run_slot(self,n=4):
        return a.book(self.row,self.cfg,n,time.monotonic()+5)

    def test_labels_paid_other_sports_and_unknown_format(self):
        from collections import Counter
        from datetime import date
        from history import record_reservation,HistoryReadError
        counts,blocked=Counter(),set()
        cells=["1","other","バドミントン","1月11日","18:00-21:00 （夜間）","2","","","使用料支払済","",""]
        def record(sport=True):
            record_reservation(cells,date(2026,12,28),counts,blocked,badminton=sport)
        record()
        evening=(self.key[0],"other","18:00-21:00")
        self.assertEqual(counts,{evening:2})
        self.assertEqual(blocked,{evening})
        cells[4]="12:00-15:00 (午後１)"
        record()
        self.assertIn((self.key[0],"other","12:00-15:00"),blocked)
        self.history.return_value=(counts,blocked)
        self.assertEqual(self.run_slot(),1)
        cells[2],cells[4],cells[5]="テニス","11:30-13:00",""
        record(False)
        self.assertEqual(len(counts),2)
        self.assertEqual(self.run_slot(),0)
        self.api.assert_called_once()
        for cells[4] in ("09:00-12:00(未知)","09:00-12:00 18:00-21:00","24:99-25:10"):
            with self.assertRaises(HistoryReadError):
                record(False)

    def test_same_slot_alternate_venue_and_later_time(self):
        rows=[self.row,dict(self.row,venue="other"),dict(self.row,time="18:00-21:00")]
        with patch.object(a,"book",return_value=1) as one:
            a.run_candidates(rows,self.cfg,time.monotonic()+5)
        self.assertEqual([c.args[0] for c in one.call_args_list],[rows[0],rows[2]])

    def test_occupied_veto_is_shared_only_for_this_exact_interval_and_cycle(self):
        later=dict(self.row,time="18:00-21:00")
        rows=[self.row,dict(self.row,venue="other"),dict(self.row,venue="third"),later]
        a.read_public_rows.return_value.append((*self.key[:2],"9999","05",later["time"],self.key[1],"昭和区"))
        self.history.side_effect=[({}, {(self.key[0],"other sport","11:00-13:00")}), ({},set()), ({},set())]
        report=a.run_candidates(rows,self.cfg,time.monotonic()+300)
        self.assertEqual(report.skipped,{"OCCUPIED":3})
        self.assertEqual(len(report.examples),1)
        self.assertEqual(self.history.call_count,2)
        self.assertEqual(self.guard.call_count,2)
        self.api.assert_called_once()
        self.assertEqual(self.api.call_args.kwargs["target"][2],later["time"])
        self.assertEqual(a.run_candidates([self.row],self.cfg,time.monotonic()+300).success,1)
        self.assertEqual(self.history.call_count,3)

    def test_history_backoff_only_before_lock_once_and_with_budget(self):
        from history import HistoryReadError
        for code,hint,delay in (("HTTP_503",None,20),("HTTP_502","32",32),("HTTP_504","0",20),("TIMEOUT",None,5)):
            failure=HistoryReadError("official history entry: "+code,retry_after=hint)
            self.history.reset_mock()
            self.history.side_effect=[failure,({self.key:1},set())]
            with patch("history.time.sleep") as sleep:
                report=a.run_candidates([self.row],self.cfg,time.monotonic()+300)
            sleep.assert_called_once_with(delay)
            self.assertEqual(self.history.call_count,2)
            self.assertEqual(report.skipped,{"OCCUPIED":1})
        self.history.side_effect=HistoryReadError("HTTP_503")
        self.history.reset_mock()
        with patch("history.time.sleep") as sleep, self.assertRaisesRegex(HistoryReadError,"HTTP_503"):
            a.run_candidates([self.row],self.cfg,time.monotonic()+300)
        sleep.assert_called_once_with(20)
        self.assertEqual(self.history.call_count,2)
        self.api.assert_not_called()

    def test_unsafe_history_retry_stops_without_wait_or_submit(self):
        from history import HistoryReadError
        for code,hint,seconds in (("HTTP_503","61",300),("HTTP_503","?",300),("HTTP_503",None,60),
                                 ("HTTP_403",None,300),("INVALID_RESERVATION_ROW",None,300)):
            self.history.reset_mock()
            self.history.side_effect=HistoryReadError(code,retry_after=hint)
            with patch("history.time.sleep") as sleep, self.assertRaisesRegex(HistoryReadError,code):
                a.run_candidates([self.row,self.row],self.cfg,time.monotonic()+seconds)
            self.history.assert_called_once()
            sleep.assert_not_called()
        self.api.assert_not_called()

    def test_cloud_confirmed_and_unknown_state_do_not_submit(self):
        self.guard.return_value["phase"]="CONFIRMED"
        self.assertEqual(self.run_slot(),0)
        self.guard.return_value["phase"]="UNEXPECTED"
        with self.assertRaisesRegex(ValueError,"GUARD_STATUS_INVALID"):
            self.run_slot()
        self.api.assert_not_called()

    def test_redacted_errors_and_dispatch_uncertainty(self):
        a.trace.start()
        a.trace.mark("HISTORY")
        self.assertEqual(a.trace.failure(ValueError("personal information")),("HISTORY","CHECK_FAILED",False))
        a.trace.start()
        a.trace.mark("SUBMIT")
        a.trace.remember(TimeoutError())
        a.trace.mark("VERIFY")
        self.assertEqual(a.trace.failure(RuntimeError()),("SUBMIT","TIMEOUT",True))
        a.trace.start()
        self.history.side_effect=RuntimeError("INVALID_RESERVATION_ROW")
        with self.assertRaises(RuntimeError) as error:
            self.run_slot()
        self.assertEqual(a.trace.failure(error.exception),("HISTORY","INVALID_RESERVATION_ROW",False))
        self.api.assert_not_called()
        self.history.assert_called_once()

    def test_missing_first_mapping_allows_an_independent_candidate(self):
        missing=dict(self.row,venue="東SC第1競技場",area="東区")
        report=a.run_candidates([missing,self.row,missing],self.cfg,time.monotonic()+5)
        self.assertEqual(report.skipped,{"MISSING":1,"SAME":1})
        self.assertEqual(report.success,1)
        self.guard.assert_called_once()
        self.history.assert_called_once()
        self.api.assert_called_once()
        self.assertEqual(self.api.call_args.kwargs["target"][:3],self.key)
        self.discord.assert_called_once()
        self.assertIn("缺本轮编号",report.text())

    def test_expired_export_conflict_and_changed_mapping_stop_entire_run(self):
        second=dict(self.row,date="2027-01-12")
        good=[(*self.key[:2],"9999","01",self.key[2],self.key[1],"昭和区")]
        conflict=good+[(*self.key[:2],"9999","02",self.key[2],self.key[1],"昭和区")]
        for reads,reason in (([[]],"EVIDENCE_UNAVAILABLE"),([conflict],"NO_UNIQUE_EVIDENCE"),
                             ([good,[]],"EVIDENCE_CHANGED")):
            with patch.object(a,"read_public_rows",side_effect=reads) as read:
                with self.assertRaisesRegex(ValueError,reason):
                    a.run_candidates([self.row,second],self.cfg,time.monotonic()+5)
                self.assertEqual(read.call_count,len(reads))
        self.api.assert_not_called()
        self.discord.assert_not_called()

    def test_history_guard_and_uncertain_submission_stop_before_next_candidate(self):
        rows=[self.row,dict(self.row,venue="other")]
        self.guard.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            a.run_candidates(rows,self.cfg,time.monotonic()+5)
        self.history.assert_not_called()
        self.guard.side_effect=None
        self.history.side_effect=RuntimeError("HISTORY_CHANGED")
        with self.assertRaisesRegex(RuntimeError,"HISTORY_CHANGED"):
            a.run_candidates(rows,self.cfg,time.monotonic()+5)
        self.api.assert_not_called()
        self.history.side_effect=None
        self.api.return_value=("STOP_UNVERIFIED",1)
        report=a.Decisions()
        with self.assertRaises(RuntimeError):
            a.run_candidates(rows,self.cfg,time.monotonic()+5,report)
        self.api.assert_called_once()
        self.assertFalse(report.skipped)
        self.assertIn("未完成 2 条",report.text(stopped=True))

    def test_overlapping_paid_booking_uses_no_personal_details_in_summary(self):
        key=self.key[0],"私人记录",self.key[2]
        self.history.return_value=({key:2},{key})
        summary=a.run_candidates([self.row],self.cfg,time.monotonic()+5)
        self.assertEqual(summary.skipped,{"OCCUPIED":1})
        self.assertNotIn(key[1],summary.text())
        self.assertIn("已有预约",summary.text())
        self.api.assert_not_called()

    @patch.dict(os.environ,GITHUB_RUN_ID="123")
    def test_filters_and_delivery_only_edit_matching_round(self):
        from contextlib import redirect_stdout
        import io
        now=datetime(2027,1,8,10,tzinfo=a.JST)
        receipt=dict(id="123",content="原空场报告")
        snapshot=dict(date="2027-01-08",slots=[self.row,dict(self.row,date="2027-01-09"),
            dict(self.row,date="2027-01-15")],verified_dates=[self.key[0],"2027-01-09"],
            run_id="123",attempt="1",discord_report=receipt)
        self.guard.side_effect=[{"authenticated":True,"enabled":True},{"phase":"EMPTY","accepted":False}]
        self.history.return_value=({self.key:1},set())
        original=Path.read_text
        def read(path,*args,**opts):
            if path.name=="booking_shared_run.json":
                return json.dumps(snapshot)
            return original(path,*args,**opts)
        output=io.StringIO()
        with patch.object(a,"scheduled",return_value=True),patch.object(a,"datetime") as clock, \
                patch.object(Path,"read_text",read),redirect_stdout(output):
            clock.now.return_value=now
            a.main()
        self.discord.assert_called_once()
        args,kw=self.discord.call_args
        self.assertEqual(kw,dict(message_id="123"))
        self.assertEqual(set(args[0]),{"content","allowed_mentions"})
        self.assertFalse(args[0]["allowed_mentions"]["parse"])
        for token in ("原空场报告","未满提前天数","日期未确认","已有预约","候选 1 条"):
            self.assertIn(token,args[0]["content"])
        self.assertNotIn("已有预约",output.getvalue())
        self.assertNotIn(self.key[1],output.getvalue())
        self.api.assert_not_called()

    def test_no_duplicate_on_bad_receipt_or_when_out_of_budget(self):
        report=a.run_candidates([self.row],self.cfg,time.monotonic()-1)
        self.assertEqual(report.skipped,{"TIMEOUT":1})
        self.assertFalse(report.attach({},self.discord))
        self.discord.assert_not_called()
        self.assertFalse(report.attach(dict(discord_report=dict(id="555",content="monitor")),self.discord))
        self.discord.assert_called_once()
        self.api.assert_not_called()

    def test_full_monitor_gate(self):
        env=dict(GITHUB_REPOSITORY="kyoku0314/nagoya-badminton-monitor-public",
                 GITHUB_EVENT_NAME="workflow_dispatch",GITHUB_REF="refs/heads/main",
                 GITHUB_RUN_ATTEMPT="1",BOOKING_MODE="AUTO",BOOKING_SUBMIT="YES",
                 BOOKING_RULES_CONFIRMED="YES",BOOKING_SINGLE_TEST="NO",
                 SINGLE_GUARD_TOKEN="fixture",DISCORD_WEBHOOK_URL="fixture")
        with patch.dict(os.environ,env,clear=True):
            self.assertFalse(a.scheduled(self.cfg))
            os.environ["FULL_MONITOR_BOOKING"]="YES"
            self.assertTrue(a.scheduled(self.cfg))
            os.environ["GITHUB_EVENT_NAME"]="push"
            self.assertFalse(a.scheduled(self.cfg))
            os.environ["GITHUB_EVENT_NAME"]="schedule"
            self.assertTrue(a.scheduled(self.cfg))
            os.environ["GITHUB_RUN_ATTEMPT"]="2"
            self.assertFalse(a.scheduled(self.cfg))

    def test_existing_slot_skips_all_counts(self):
        for count in (1,2,3,4):
            self.history.return_value=({self.key:count},set())
            self.assertEqual(self.run_slot(),0)
        self.api.assert_not_called()
        self.discord.assert_not_called()

    def test_empty_slot_books_once_and_notifies(self):
        self.assertEqual(self.run_slot(),1)
        self.api.assert_called_once()
        self.discord.assert_called_once()
        text=self.discord.call_args.args[0]["content"]
        for part in (*self.key,"周一","新增 1 面","共 1 面"):
            self.assertIn(part,text)

    def test_cancel_pending_conflict(self):
        for phase in ("SUPPRESSED","PENDING","CONFLICT"):
            self.guard.return_value["phase"]=phase
            self.assertEqual(self.run_slot(),0)
        self.api.assert_not_called()

    def test_observed_count_and_budget(self):
        self.api.return_value=("VERIFIED_ONE",1)
        self.assertEqual(self.run_slot(),1)
        self.api.return_value=("VERIFIED_ONE",4)
        self.assertEqual(self.run_slot(1),1)

    def test_unknown_stops(self):
        self.api.return_value=("STOP_UNVERIFIED",2)
        with self.assertRaises(RuntimeError):self.run_slot()
        self.discord.assert_not_called()
        self.api.assert_called_once()

    def test_missing_receipt_stops(self):
        self.discord.return_value=None
        with self.assertRaises(RuntimeError):self.run_slot()
        self.api.assert_called_once()

    def test_conflicting_venue(self):
        self.history.return_value=({(self.key[0],"other",self.key[2]):1},set())
        self.assertEqual(self.run_slot(),0)
        self.api.assert_not_called()

    @patch.dict(os.environ,GITHUB_RUN_ID="123")
    def test_current_scan(self):
        now=datetime(2027,1,8,10,tzinfo=a.JST)
        s=dict(date="2027-01-08",slots=[self.row],verified_dates=[self.key[0]],run_id="123",attempt="1")
        self.assertEqual(a.select(s,self.cfg,now),[self.row])
        self.assertEqual(a.select(dict(s,verified_dates=[]),self.cfg,now),[])
        with self.assertRaises(ValueError):a.select(dict(s,run_id="old"),self.cfg,now)
        self.assertFalse(a.scheduled(self.cfg))

if __name__=="__main__":unittest.main()
